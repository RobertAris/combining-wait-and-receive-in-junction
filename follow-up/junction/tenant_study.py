"""Acquire the tenant-churn pilot and held data with the existing pair sequencer.

stage PILOT_STAMP HELD_STAMP publishes two plans under tenant-churn/HELD_STAMP.
pilot/held HELD_STAMP --plan-sha256 SHA require the respective printed plan hash.
The lead supplies pilot-admission.json in the stage directory with schema=1,
passed=true, pilot_plan_sha256, pilot_manifest_sha256, held_plan_sha256, and
admitted_ns (Unix nanoseconds after the pilot manifest finished_ns). Plan and
manifest hashes are SHA-256 of the exact file bytes. Acquisition stdout reports
the manifest path, digest, and acquired/planned counts. Its complete field
describes acquisition, with qualification performed by the offline reducer.
All paths in the evidence manifests are relative to burst/.
"""
import argparse
import contextlib
from copy import deepcopy
import hashlib
import importlib
from itertools import groupby
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from types import SimpleNamespace


HERE = Path(__file__).resolve().parent
FOLLOWUP = HERE.parent
ACTOR = HERE / 'tenant_actor.py'
SCHEMA = 1
MODES = ('hw50', 'shared')
RATE, SECS, BG_SECS, PORT = 4000, 24, 8, 44141
SERVICE_LIMIT = 240
ACTOR_LIMIT, ACTOR_STOP = 60, 3
ROLES = {'dedicated': (), 'alone': (), 'quiet': ('quiet',), 'pulse': ('pulse', 'sentinel')}
SEEDS = {'pilot': (80611,), 'held': tuple(range(80621, 80626))}
STAMP = {'pilot': 'jf-chp-', 'held': 'jf-cha-'}
SOURCE_FILES = (
    'junction/tenant_study.py', 'junction/tenant-churn.md', 'junction/study.py',
    'junction/configs.py', 'junction/worker_profiles.py', 'junction/ias_cpu_snapshot.py',
    'junction/smt_operator.py', 'junction/smt_bitmap.py', 'junction/placement_residency.py',
    'junction/held_custody.py', 'junction/pacing.py',
    'ias/campaign.py', 'burst/capacity_trial.py', 'burst/remote_trial.py',
    'burst/stack_period.py', 'burst/client_group.py', 'burst/capacity_campaign.py',
    'burst/capacity_analysis.py', 'burst/compare_capacity.py',
)
METHOD = dict(rate=RATE, seconds=SECS, port=PORT, guest_seconds=BG_SECS,
              worker_output='file', be_qdelay_us=1, foreground_qdelay_us=50,
              physical_cpus=[2, 3, 4], supervisor_cpu=0, transient_cpu=4,
              pulse_count=6, pulse_interval_ns=1_000_000_000, slot_limit_ns=750_000_000,
              schedule='sync', service_role='isolated', minimum_rps_fraction=.98,
              p99_us_max=200, minimum_pacing_fraction=.99, stressed_gain_minimum=.10,
              interval_confidence=.95, dedicated_mode='hw50')


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def valid_sha(value):
    return type(value) is str and re.fullmatch(r'[a-f0-9]{64}', value) is not None


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        need(key not in result, 'duplicate JSON field ' + key)
        result[key] = value
    return result


def read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique_fields)


def save(path, record):
    # Publish the complete receipt atomically without replacing a prior record.
    with tempfile.NamedTemporaryFile(dir=path.parent) as pending:
        pending.write((json.dumps(record, indent=2, sort_keys=True, allow_nan=False) + '\n').encode())
        pending.flush()
        os.link(pending.name, path)


def stamp(value, stage):
    need(type(value) is str and re.fullmatch(STAMP[stage] + r'[a-z0-9]+(?:-[a-z0-9]+)*', value)
         and len(value) <= 38, 'invalid ' + stage + ' stamp')
    return value


def order(stage, name):
    """Return the immutable flat acquisition order, including common denominators."""
    stamp(name, stage)
    rows = []
    for block, seed in enumerate(SEEDS[stage], 1):
        prefix = f'{name}-b{block}'
        den = prefix + '-ded'
        dedicated = dict(case=den, block=block, seed=seed, mode=MODES[0], role='dedicated',
                         epoch=None, alone=None, ded=den)
        if block % 2:
            rows.append(dedicated)
        for mode in (MODES if block % 2 else MODES[::-1]):
            epoch = f'{prefix}-{mode}'
            alone = epoch + '-alone'
            if stage == 'pilot':
                roles = ('alone', 'pulse')
            else:
                # The two factors cross in each four-block cycle. Mode order flips
                # each block, and the first co-run condition flips every two blocks.
                co = ('quiet', 'pulse') if (block - 1) % 4 < 2 else ('pulse', 'quiet')
                roles = ('alone', *co) if block % 2 else (*co, 'alone')
            for role in roles:
                rows.append(dict(case=f'{epoch}-{role}', epoch=epoch, block=block,
                                 seed=seed, mode=mode, role=role, alone=alone, ded=den))
        if not block % 2:
            rows.append(dedicated)
    return rows


def plan_for(stage, deployment, deployment_sha, schedules):
    name = deployment['stamps'][stage]
    return dict(schema=SCHEMA, study='tenant-churn', stage=stage, stamp=name,
                created_ns=deployment['created_ns'], deployment_sha256=deployment_sha,
                method=deepcopy(METHOD), schedules=dict(schedules), rows=order(stage, name))


def check_plan(plan, stage, deployment, deployment_sha, schedules):
    # JSON equality alone admits bools as integers. Compare canonical encodings.
    expected = plan_for(stage, deployment, deployment_sha, schedules)
    need(json.dumps(plan, sort_keys=True) == json.dumps(expected, sort_keys=True),
         'plan differs from frozen method, schedule, or deployment')


def guard(launch, stop, seconds, *, now=None, launch_margin=0):
    now = time.time() if now is None else now
    if not (now + launch_margin < launch and now + seconds < stop):
        raise TimeoutError('insufficient authorized launch window')


def dependencies():
    need(not sys.flags.optimize, 'upstream acquisition checks require assertions')
    sys.dont_write_bytecode = True
    for directory in (HERE, FOLLOWUP / 'burst', FOLLOWUP / 'ias'):
        sys.path.insert(0, str(directory))
    modules = dict(C='configs', R='remote_trial', T='capacity_trial', S='study',
                   P='worker_profiles', B='stack_period', O='ias_cpu_snapshot',
                   H='held_custody', F='pacing', M='smt_operator')
    deps = SimpleNamespace(**{key: importlib.import_module(name) for key, name in modules.items()})
    # configs.phase imports inventory() from stack_period. Its globals are the
    # scanner module's globals, including this process-local SCAN program.
    if 'junction-churn-jf-' not in deps.B.SCAN:
        prefix = "pending=[str(p) for run"
        need(deps.B.SCAN.count(prefix) == 1, 'unrecognized inventory scanner')
        supplement = """for group in Path('/sys/fs/cgroup/system.slice').glob('junction-churn-jf-*.service'):
 if re.fullmatch(r'junction-churn-jf-ch[pa]-[a-z0-9-]+-(pulse|quiet|sentinel)[.]service',group.name):
  try:
   lines=(group/'cgroup.events').read_text().splitlines()
   if 'populated 1' in lines:matches.append(str(group))
   elif 'populated 0' not in lines:raise ValueError('unreadable churn cgroup state')
  except FileNotFoundError:
   if group.exists():raise
"""
        boots = {h['root']+'/followup': h['boot'] for h in (deps.R.server, deps.R.client)}
        boot_check = "expected_boot = " + repr(boots) + "[str(base)]\nif Path('/proc/sys/kernel/random/boot_id').read_text().strip()!=expected_boot:raise ValueError('inventory boot changed')\n"
        unit_check = """import subprocess
active=subprocess.check_output(['systemctl','list-units','--no-legend','--plain','--all','--state=active,activating,deactivating,reloading','junction-churn-jf-*.service'],text=True,timeout=4)
for line in active.splitlines():
 if line.strip():
  name=line.split()[0]
  if re.fullmatch(r'junction-churn-jf-ch[pa]-[a-z0-9-]+-(pulse|quiet|sentinel)[.]service',name):matches.append(name)
"""
        deps.B.SCAN = deps.B.SCAN.replace(prefix, boot_check + supplement + unit_check + prefix)
        compile(deps.B.SCAN, '<churn-guard>', 'exec')
    return deps


def schedules_for(deps):
    schedules = {}
    with tempfile.TemporaryDirectory() as folder:
        for seeds in SEEDS.values():
            for seed in seeds:
                path = Path(folder) / str(seed)
                count = deps.T.schedule(path, RATE, SECS, 0, 1, 'sync', seed)
                need(count == RATE * SECS, 'unexpected schedule length')
                schedules[str(seed)] = digest(path)
    return schedules


# The runtime pins come from the accepted deployment receipts. Compare staged
# files and both boot/hardware identities with a single read-only probe per host.
HOST_PROBE = r"""
import hashlib,json,os,platform,sys
from pathlib import Path
boot,files,cpus=json.loads(sys.argv[1])
boot_file=Path('/proc/sys/kernel/random/boot_id')
def check_boot():
    if boot_file.read_text().strip()!=boot:
        raise ValueError('unexpected host boot')
check_boot()
pins={}
for name in files:
    path=Path(name)
    if path.resolve(strict=True)!=path or not path.is_file():
        raise ValueError('not a regular deployed path: '+name)
    with path.open('rb') as stream:
        pins[name]=hashlib.file_digest(stream,'sha256').hexdigest()
cpu_root=Path('/sys/devices/system/cpu')
topology={}
for cpu in cpus:
    folder=cpu_root/f'cpu{cpu}'/'topology'
    topology[str(cpu)]={key:(folder/key).read_text().strip() for key in
        ('physical_package_id','core_id','thread_siblings_list')}
check_boot()
print(json.dumps(dict(boot=boot,kernel=platform.release(),machine=platform.machine(),
    online=(cpu_root/'online').read_text().strip(),topology=topology,pins=pins)))
"""


def host_probe(deps, host, pins, cpus):
    remote = deps.R
    out = json.loads(remote.get(host, ['/usr/bin/taskset', '-c', '0', '/usr/bin/python3',
                                      '-c', HOST_PROBE, json.dumps([host['boot'], sorted(pins), cpus])]))
    need(out['pins'] == pins, 'deployed software or actor hash changed')
    return out


def pins_for(deps):
    cfg, remote = deps.C, deps.R
    spec = cfg.share_spec()
    need(spec['label'] == 'hw50be1' and spec['base_mode'] == 'hw50'
         and spec['base_wake'] == 'hw' and spec['qdelay'] == 50 and spec['be_delay'] == 1,
         'candidate is not the matched hw50be1 profile')
    server_pins = read(remote.raw / 'server-software.json')
    server_pins = {name: server_pins[name] for name in (
        remote.svcroot + '/service-bin/usr/bin/memcached',
        remote.server['root'] + '/baseline/build/junction/junction_run')}
    client_pins = {name: pin for name, pin in read(remote.raw / 'client-software.json').items()
                   if name.endswith(('/mc_coordinated', '/client_group.py'))}
    need(remote.clroot + '/mc_coordinated' in client_pins, 'missing coordinated client ELF pin')
    # client_group.py is deployed from this collector source.
    client_pins[remote.clroot + '/client_group.py'] = digest(FOLLOWUP / 'burst/client_group.py')
    stock = read(cfg.OUT / 'config-input-digests.json')
    stock.update(read(cfg.OUT / 'file-worker-inputs.json'))
    for names, pins in (
        (('start_hw.py', 'host_hw50.py', 'foreground-hw50.config', 'guest_file_hw_1.py'), stock),
        (('start_shared.py', 'host_shared.py', 'foreground-shared.config', 'guest_file_shared_1.py',
          'record_shared.py', 'isolate_shared.py', 'host_sharedbase.py', 'share-software.json'), spec['pins']),
    ):
        server_pins.update({f'{remote.svcroot}/{name}': pins[name] for name in names})
    io = {}
    for mode, sha in zip(MODES, (deps.M.STOCK, spec['digest']), strict=True):
        argv = cfg.expected(cfg.MODES[mode][0])
        io[mode] = dict(argv=argv, sha256=sha)
        server_pins[argv[0]] = sha
    need(all(valid_sha(pin) for pin in (*server_pins.values(), *client_pins.values())),
         'malformed deployment digest')
    return io, server_pins, client_pins


def local_pins(deps):
    raw = deps.R.raw
    paths = (
        deps.R.ops / 'current-placement.json', raw / 'server-software.json',
        raw / 'client-software.json', raw / 'ias/build-receipt.json',
        deps.C.OUT / 'config-input-digests.json', deps.C.OUT / 'file-worker-inputs.json',
        deps.C.OUT / 'share-profile.json',
    )
    return {os.path.relpath(path, raw): digest(path) for path in paths}


def hardware(deps, server_pins, client_pins):
    remote = deps.R
    result = dict(server=host_probe(deps, remote.server, server_pins, [0, 2, 3, 4]),
                  client=host_probe(deps, remote.client, client_pins, [0, 8]))
    topology = result['server']['topology']
    need(all(topology[str(cpu)]['thread_siblings_list'] == f'{cpu},{cpu + 16}' for cpu in (2, 3, 4))
         and len({(topology[str(cpu)]['physical_package_id'], topology[str(cpu)]['core_id'])
                  for cpu in (2, 3, 4)}) == 3, 'physical CPU budget differs')
    return result


def assert_idle(deps, path):
    state = deps.B.inventory()
    save(path, state)
    need(set(state) == {'server', 'client'} and
         all(not s['processes'] and not s['policies'] for s in state.values()),
         'another experiment is active on the pair')


def directory_for(deps, held_stamp):
    return deps.C.OUT / 'tenant-churn' / stamp(held_stamp, 'held')


def stage(deps, pilot_stamp, held_stamp):
    stamp(pilot_stamp, 'pilot')
    folder = directory_for(deps, held_stamp)
    remote = deps.R
    source = ACTOR.read_bytes()
    actor_sha = hashlib.sha256(source).hexdigest()
    compile(source, ACTOR.name, 'exec')
    io, server_pins, client_pins = pins_for(deps)
    receipts = local_pins(deps)
    sources = {name: digest(FOLLOWUP / name) for name in SOURCE_FILES}
    schedule_pins = schedules_for(deps)
    remote.check_live()
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    assert_idle(deps, folder / 'stage-inventory-before.json')
    (folder.parent / 'pilot-stamps' / pilot_stamp).mkdir(parents=True, exist_ok=False)
    captured = folder / ACTOR.name
    with captured.open('xb') as output:
        output.write(source)
    parent = f'{remote.svcroot}/tenant-actors'
    staged = f'{parent}/{held_stamp}/tenant_actor-{actor_sha}.py'
    remote.get(remote.server, ['mkdir', '-p', parent])
    remote.get(remote.server, ['mkdir', '--', str(Path(staged).parent)])
    remote.put(remote.server, captured, staged)
    observed = hardware(deps, {**server_pins, staged: actor_sha}, client_pins)
    assert_idle(deps, folder / 'stage-inventory-after.json')
    deployment = dict(schema=SCHEMA, created_ns=time.time_ns(), sources=sources,
                      stamps=dict(pilot=pilot_stamp, held=held_stamp), scheduler=io,
                      local_pins=receipts, hardware=observed,
                      launch_cutoff=remote.LAUNCH_AT, stop_cutoff=remote.STOP_AT,
                      actor=dict(path=staged, sha256=actor_sha, local=ACTOR.name))
    save(folder / 'deployment.json', deployment)
    deployment_sha = digest(folder / 'deployment.json')
    result = dict(action='stage', directory=str(folder), deployment_sha256=deployment_sha)
    for role in SEEDS:
        path = folder / f'{role}-plan.json'
        save(path, plan_for(role, deployment, deployment_sha, schedule_pins))
        result[role + '_plan_sha256'] = digest(path)
    return result


def verify_stage(deps, folder, deployment):
    verify_sources(folder, deployment)
    need(local_pins(deps) == deployment['local_pins'], 'local deployment changed')
    actor = deployment['actor']
    io, server_pins, client_pins = pins_for(deps)
    need(io == deployment['scheduler'] and
         hardware(deps, {**server_pins, actor['path']: actor['sha256']}, client_pins) == deployment['hardware'],
         'deployment or empirical hardware changed')


def verify_sources(folder, deployment):
    need(digest(ACTOR) == digest(folder / ACTOR.name) == deployment['actor']['sha256'],
         'actor source differs from the staged capture')
    need({name: digest(FOLLOWUP / name) for name in SOURCE_FILES} == deployment['sources'],
         'collector source changed')


UNIT_PROBE = r"""
import json,stat,subprocess,sys,time
from pathlib import Path
boot,unit,role_path=sys.argv[1:]
boot_file=Path('/proc/sys/kernel/random/boot_id')
base=Path('/sys/fs/cgroup')
expected='/system.slice/'+unit
if boot_file.read_text().strip()!=boot or not (base/'cgroup.controllers').is_file():
    raise ValueError('wrong boot or unsupported cgroup hierarchy')
properties=['LoadState','ActiveState','SubState','MainPID','ControlGroup','InvocationID']
p=subprocess.run(['/usr/bin/systemctl','show','--no-pager','--all',
                  *['--property='+key for key in properties],'--',unit],
                 capture_output=True,text=True,timeout=3)
state=dict(line.split('=',1) for line in p.stdout.splitlines())
if p.returncode!=0 or set(state)!=set(properties) or state['ControlGroup'] not in ('',expected):
    raise ValueError('systemd could not establish unit custody')
events=base / expected.lstrip('/') / 'cgroup.events'
try:
    lines=events.read_text().splitlines()
    populated={'populated 0':False,'populated 1':True}[
        next(line for line in lines if line.startswith('populated '))]
except FileNotFoundError:
    lines=[]
    populated=False
role=Path(role_path)
try:
    info=role.lstat()
except FileNotFoundError:
    exists=False
else:
    if not stat.S_ISDIR(info.st_mode) or role.resolve(strict=True)!=role:
        raise ValueError('unexpected actor output path')
    exists=True
if boot_file.read_text().strip()!=boot:
    raise ValueError('boot changed during unit inspection')
print(json.dumps(dict(boot=boot,wall_ns=time.time_ns(),host_ns=time.monotonic_ns(),
                      unit=unit,state=state,events=lines,populated=populated,exists=exists,
                      systemctl_exit=p.returncode,systemctl_stderr=p.stderr)))
"""


def empty_unit(probe, boot, unit):
    state = probe['state']
    return (type(probe.get('systemctl_exit')) is int and probe['systemctl_exit'] == 0
            and set(state) == {'LoadState','ActiveState','SubState','MainPID','ControlGroup','InvocationID'}
            and state['SubState'] == 'dead' and state['InvocationID'] == ''
            and probe['boot'] == boot and probe['unit'] == unit and probe['populated'] is False
            and state['LoadState'] == 'not-found' and state['ActiveState'] == 'inactive'
            and state['MainPID'] == '0' and state['ControlGroup'] == '')


def actor_command(actor_path, row, role, scheduler):
    need(role in ROLES[row['role']], 'actor role differs from the plan')
    case = row['case']
    unit = f'junction-churn-{case}-{role}.service'
    return unit, [
        'sudo', '-n', 'systemd-run', '--quiet', '--wait', '--collect',
        f'--unit={unit.removesuffix(".service")}', '--property=RuntimeMaxSec=60s',
        '--property=KillMode=control-group', '--property=TimeoutStopSec=3s',
        '/usr/bin/taskset', '-c', '0', '/usr/bin/python3', actor_path, role, case,
        row['mode'], str(scheduler['pid']), str(scheduler['start_ticks']), scheduler['sha256'],
    ]


class ActorRun:
    """One owned systemd invocation, with an immutable result even on failure."""

    def __init__(self, deps, cell, row, role, actor, scheduler):
        self.remote = deps.R
        self.folder = cell / role
        self.folder.mkdir()
        self.unit, self.command = actor_command(actor['path'], row, role, scheduler)
        self.path = f"{self.remote.svcroot}/churn/{row['case']}/{role}"
        self.boot = scheduler['boot']
        self.proc = None
        self.dispatched = False

    def probe(self):
        remote = self.remote
        return json.loads(remote.get(remote.server, ['sudo', '-n', '/usr/bin/taskset', '-c', '0',
                           '/usr/bin/python3', '-c', UNIT_PROBE, self.boot, self.unit, self.path], timeout=8))

    def prepare(self, *, before_host_ns=None):
        before = self.probe()
        save(self.folder / 'before.json', before)
        need(empty_unit(before, self.boot, self.unit) and before['exists'] is False and not before['events'],
             'actor unit or output already exists')
        if before_host_ns is not None:
            need(before['host_ns'] > before_host_ns, 'sentinel precedes the measured window')
        self.latest = min(self.remote.LAUNCH_AT, before['wall_ns'] / 1e9 + 8)

    def start(self):
        remote = self.remote
        guard(remote.LAUNCH_AT, remote.STOP_AT, ACTOR_LIMIT + ACTOR_STOP + 3)
        # Limit SSH dispatch time on the host as well. The wrapper execs the
        # pinned systemd-run interface after its independent boot/time check.
        wrapped = ['/usr/bin/python3', '-c', remote.run_single, self.boot, self.latest,
                   remote.STOP_AT, str(ACTOR_LIMIT + ACTOR_STOP + 1), *self.command]
        save(self.folder / 'command.json',
             dict(argv=self.command, ssh_argv=wrapped, remote=self.path, unit=self.unit,
                  started_ns=time.time_ns()))
        self.dispatched = True
        with (self.folder / 'supervisor.log').open('xb') as log:
            self.proc = subprocess.Popen(remote.ssh(remote.server, wrapped), stdout=log,
                                         stderr=subprocess.STDOUT)

    def finish(self):
        rc, after, archive_sha = None, None, None
        issues = []
        try:
            if self.proc is not None:
                try:
                    rc = self.proc.wait(timeout=ACTOR_LIMIT + ACTOR_STOP + 5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()  # Only the local SSH client. systemd owns the remote cgroup.
                    self.proc.wait(timeout=3)
                    issues.append('attached systemd-run timed out')
            if self.dispatched:
                deadline = time.monotonic() + ACTOR_LIMIT + ACTOR_STOP + 10
                while True:
                    try:
                        after = self.probe()
                    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                        if time.monotonic() >= deadline:
                            raise TimeoutError('actor custody could not be verified') from exc
                    else:
                        drained = empty_unit(after, self.boot, self.unit)
                        # An ambiguous SSH exit can precede delivery of the
                        # remote exec. Wait until the launch window has closed.
                        if drained and (rc == 0 or after['wall_ns'] / 1e9 >= self.latest):
                            break
                    if time.monotonic() >= deadline:
                        raise TimeoutError('actor unit did not drain')
                    time.sleep(.25)
                save(self.folder / 'after.json', after)
                if after['exists']:
                    archive = self.folder / 'evidence.tar.gz'
                    try:
                        self.remote.capture_role(self.remote.server, self.path, archive)
                        need(archive.stat().st_size > 0, 'empty actor transfer')
                        archive_sha = digest(archive)
                        end = self.probe()
                        save(self.folder / 'after-transfer.json', end)
                        need(empty_unit(end, self.boot, self.unit) and end['exists'],
                             'actor custody changed during transfer')
                    except Exception as exc:
                        archive_sha = None
                        issues.append(str(exc))
                else:
                    issues.append('missing actor output directory')
            if rc != 0:
                issues.append('actor exit was not zero')
        except Exception as exc:
            issues.append(str(exc))
            if self.dispatched:
                # The name was derived from an exclusive case stamp. Keep the
                # boot check and the stop in the same remote invocation.
                stop = """import subprocess,sys
from pathlib import Path
if Path('/proc/sys/kernel/random/boot_id').read_text().strip()!=sys.argv[1]:raise ValueError('boot changed')
subprocess.run(['/usr/bin/systemctl','stop','--',sys.argv[2]],timeout=7)
"""
                try:
                    self.remote.get(self.remote.server, ['sudo', '-n', 'python3', '-c', stop, self.boot, self.unit], timeout=10)
                    after = self.probe()
                    save(self.folder / 'recovery-probe.json', after)
                except Exception as recovery_error:
                    issues.append('owned unit recovery: ' + str(recovery_error))
            raise
        finally:
            save(self.folder / 'result.json',
                 dict(schema=SCHEMA, exit=rc, drained=after is not None and empty_unit(after, self.boot, self.unit),
                      archive_sha256=archive_sha, issues=issues, finished_ns=time.time_ns()))


def scheduler_snapshot(deps, path, mode, deployment):
    cfg, remote = deps.C, deps.R
    state = read(remote.ops / 'current-scheduler.json')
    pins = deployment['scheduler'][mode]
    pid, ticks = int(state['pid']), int(state['start_ticks'])
    need(pid > 0 and ticks > 0 and state['boot'] == remote.server['boot'], 'wrong scheduler stamp')
    deps.O.snapshot(path, pins['argv'])
    row = read(path)
    proc = f'/proc/{pid}/exe'
    boot_file = '/proc/sys/kernel/random/boot_id'
    boot = remote.get(remote.server, ['cat', boot_file]).strip()
    actual = remote.get(remote.server, ['sudo', '-n', 'sha256sum', proc]).split()[0]
    need(row['pid'] == pid and row['start_ticks'] == ticks and boot == state['boot']
         and actual == pins['sha256'] and json.loads(cfg.live()) == pins['argv']
         and remote.get(remote.server, ['cat', boot_file]).strip() == boot,
         'live scheduler differs from frozen deployment')
    return dict(pid=pid, start_ticks=ticks, boot=boot, sha256=actual, argv=pins['argv'])


def bind_scheduler(phase, identity):
    io = phase['iokernel']
    need(phase['boot'] == identity['boot'] and io['pid'] == identity['pid']
         and io['sha256'] == identity['sha256'], 'workload used a different scheduler')


def verify_guest(deps, row, scheduler):
    name, mode = row['case'], row['mode']
    deps.P.verify_config(name, mode, 'file', 1)
    guest = deps.S.verified_guest(name, scheduler['argv'])
    files = deps.M.read_archive(deps.R.raw / 'ias/guests' / name / 'evidence.tar.gz',
                                ['receipt.json', 'samples.jsonl'])
    receipt = files['receipt.json']
    bind_scheduler(receipt['phase'], scheduler)
    need(all(receipt['scheduler'][key] == scheduler[key] for key in ('start_ticks', 'pid', 'argv')),
         'guest used a different scheduler process')
    counts = {}
    for sample in files['samples.jsonl']:
        worker = sample['worker']
        cpu = worker['cpu']
        need(sample['scheduler']['start_ticks'] == scheduler['start_ticks']
             and sample['scheduler']['pid'] == scheduler['pid'] and sample['scheduler']['cpu'] == 3
             and all(worker[key] == receipt['child'][key] for key in ('pid', 'start_ticks')),
             'sampled guest or scheduler process changed')
        counts[str(cpu)] = counts.get(str(cpu), 0) + 1
    return dict(verified=guest, sampled_cpus=counts)


def capture_cache(deps, row, cell, epoch, scheduler, plan, deployment):
    remote, study = deps.R, deps.S
    co = row['role'] in ('quiet', 'pulse')
    role = row['role']
    actor = ActorRun(deps, cell, row, role, deployment['actor'], scheduler) if co else None
    guard(remote.LAUNCH_AT, remote.STOP_AT, SECS + 40)
    before = remote.stats(PORT)
    save(cell / 'counts-before.json', before)

    @contextlib.contextmanager
    def observer(folder, ids, bg):
        if actor:
            actor.prepare()
        guard(remote.LAUNCH_AT, remote.STOP_AT, ACTOR_LIMIT + ACTOR_STOP + 3,
              launch_margin=SECS + 20 if co else 0)
        # Enter the repository's unmodified guest observer and run the actor
        # alongside it. The actor waits for the verified guest on the host.
        with study.observer(folder, ids, bg, row['mode'], co, None):
            if actor:
                actor.start()
            yield

    try:
        case = deps.T.case(row['case'], 'isolated', [PORT], RATE, 'sync', row['seed'], SECS,
                           epochs=[epoch], observer=observer)
    finally:
        if actor:
            actor.finish()

    after = remote.stats(PORT)
    save(cell / 'counts-after.json', after)
    try:
        screen = study.summarize(case)
        n = screen['per_service'][0]['n']
        remote.dump(case / 'counts.json', dict(before=before, after=after, n=n))
        if not study.witness(before, after, n):
            remote.dump(case / 'count-discrepancy.json', dict(scheduled=n, reason='external counters differ'))
    finally:
        if role == 'pulse':
            # case() has joined the client and guest. The actor's unit has
            # drained, and the counts witness predates this reuse attempt.
            sentinel = ActorRun(deps, cell, row, 'sentinel', deployment['actor'], scheduler)
            try:
                sentinel.prepare(before_host_ns=read(actor.folder / 'after.json')['host_ns'])
                sentinel.start()
            finally:
                sentinel.finish()
    receipt = deps.H._check_receipts(case, row['seed'])
    need(receipt['schedule_sha256'] == plan['schedules'][str(row['seed'])]
         and receipt['client_sha256'] == deployment['hardware']['client']['pins'][remote.clroot + '/mc_coordinated'],
         'measured schedule or client ELF differs from plan')
    need(receipt['start_wall_ns'] < round(remote.LAUNCH_AT * 1e9)
         and receipt['end_wall_ns'] < round(remote.STOP_AT * 1e9), 'client crossed an authorized cutoff')
    raw = deps.H._check_raw(case, receipt['origin_ns'], receipt['schedule_sha256'])
    need(raw['rows'] == RATE * SECS, 'incomplete measured schedule')
    return dict(guest=verify_guest(deps, row, scheduler) if co else None, screen=screen,
                client=dict(receipt=receipt, raw=raw), counts_ok=study.witness(before, after, n) and n == RATE * SECS)


def evidence_files(deps, *folders):
    raw = deps.R.raw
    result = {}
    for folder in folders:
        if folder.is_dir():
            for path in sorted(folder.rglob('*')):
                need(not path.is_symlink(), 'unexpected evidence symlink')
                if path.is_file():
                    result[str(path.relative_to(raw))] = digest(path)
    return result


def role_complete(folder, boot, unit, require_success):
    result = read(folder / 'result.json')
    if (result['schema'] != SCHEMA or result['drained'] is not True
            or not valid_sha(result['archive_sha256'])
            or digest(folder / 'evidence.tar.gz') != result['archive_sha256']):
        return False
    if require_success and (type(result['exit']) is not int or result['exit'] != 0 or result['issues'] != []):
        return False
    if require_success:
        with tarfile.open(folder / 'evidence.tar.gz', 'r:gz') as archive:
            entries = [entry for entry in archive if entry.name.removeprefix('./') == 'actor.json']
            need(len(entries) == 1 and entries[0].isfile() and entries[0].size <= 4_000_000,
                 'actor archive lacks a unique bounded receipt')
            actor = json.loads(archive.extractfile(entries[0]).read(), object_pairs_hook=unique_fields)
        need(actor['ok'] is True and f"junction-churn-{actor['case']}-{actor['action']}.service" == unit
             and actor['action'] == folder.name and actor['boot'] == boot
             and [slot['number'] for slot in actor['slots']] == list(range(1, 2 if folder.name == 'sentinel' else 7))
             and all(slot['ok'] is True for slot in actor['slots']), 'actor receipt does not bind its case and roles')
    before, after, transfer = (read(folder / (step + '.json')) for step in
                               ('before', 'after', 'after-transfer'))
    return (read(folder / 'command.json')['unit'] == unit
            and all(empty_unit(p, boot, unit) for p in (before, after, transfer))
            and before['exists'] is False and after['exists'] is True and transfer['exists'] is True
            and before['host_ns'] < after['host_ns'] < transfer['host_ns'])


def roles_complete(deps, cell, row, *, require_success=True):
    try:
        return all(role_complete(cell / role, deps.R.server['boot'],
                   f"junction-churn-{row['case']}-{role}.service", require_success)
                   for role in ROLES[row['role']])
    except (OSError, tarfile.TarError, TypeError, ValueError, KeyError):
        return False


def begin_cell(run, row, plan_sha):
    cell = run / 'cells' / row['case']
    cell.mkdir(mode=0o700, parents=True, exist_ok=False)
    save(cell / 'intent.json', dict(schema=SCHEMA, started_ns=time.time_ns(),
                                   plan_sha256=plan_sha, **row))
    return cell


def cache_cpus(deps, row, window, scheduler):
    epoch = deps.R.raw / 'services' / row['epoch']
    fs = deps.M.read_archive(epoch / 'host.tar.gz', ['verified-server.json', 'task-samples.jsonl'])
    ready = fs['verified-server.json']
    need(ready == read(epoch / 'verified-server.json'), 'cache archive and receipt disagree')
    bind_scheduler(ready['phase'], scheduler)
    need(ready['scheduler_argv'] == scheduler['argv'], 'cache used a different scheduler')
    if 'scheduler' in ready:
        need(all(ready['scheduler'][key] == scheduler[key] for key in ('pid', 'start_ticks', 'argv')),
             'cache used a different scheduler process')
    pid = str(ready['pid'])
    allowed = {4} if row['mode'] == MODES[0] else {2, 4}
    counts, starts = {}, set()
    for sample in fs['task-samples.jsonl']:
        if window[0] < sample['monotonic_ns'] < window[1]:
            need(str(sample['pid']) == pid and set(sample['threads']) == {pid},
                 'foreground process or thread count changed')
            thread = sample['threads'][pid]
            fields = thread['stat'].rsplit(')', 1)[1].split()
            starts.add(int(fields[19]))
            cpu = int(fields[36])
            need(cpu in allowed and thread['cpus'] == [cpu], 'foreground escaped its CPU allocation')
            counts[str(cpu)] = counts.get(str(cpu), 0) + 1
    need(sum(counts.values()) >= 3 and len(starts) == 1, 'insufficient stable foreground samples')
    return counts


def compare_cache(deps, row, cell, captured, scheduler):
    raw, study = deps.R.raw, deps.S
    path = raw / 'capacity' / row['case']
    result = dict(audit=study.audit(row))
    window = read(path / 'analysis.json')['common_server_window_ns']
    need(window and window[0] < window[1], 'missing verified measured GET window')
    result.update(window_host_ns=window, foreground_cpus=cache_cpus(deps, row, window, scheduler))
    if captured['guest'] is not None:
        guest = captured['guest']['verified']
        need(window[0] < guest['host_start_ns'] < guest['host_end_ns'] < window[1],
             'compressor was not fully overlapped by the measured GET window')
        overlap = (guest['first_verified_ns'], guest['last_verified_ns'])
        result['overlap_host_ns'] = overlap
        result['overlap_foreground_cpus'] = cache_cpus(deps, row, overlap, scheduler)
        if row['role'] == 'pulse':
            start = read(cell / 'sentinel/before.json')['host_ns']
            need(start > window[1], 'sentinel did not start after the measured GET window')
        alone = raw / 'capacity' / row['alone']
        subsets = study.detail(path, alone, guest)
        writes = deps.F.first_writes(path, alone, guest)
        # The detailed reducer reports infinity for a lost GET. Preserve
        # the failure count and gate while serializing nonfinite percentiles.
        result['protected'] = [
            {key: None if value == float('inf') else value for key, value in subset.items()} | pace
            for subset, pace in zip(subsets, writes, strict=True)
        ]
        result['protected_gate'] = all(s['subset_gate'] and min(s['full_write'], s['overlap_write']) >= .99
                                       for s in result['protected'])
    result['acquisition_gate'] = (captured['counts_ok'] and result['audit']['gate']
                                  and result.get('protected_gate', True) and roles_complete(deps, cell, row))
    return result


def record_cell(deps, cell, row, captured, error=None):
    raw = deps.R.raw
    name = row['case']
    if row['epoch'] is not None:
        folders = [raw / 'capacity' / name]
    else:
        folders = []
    if row['role'] != 'alone':
        folders.append(raw / 'ias/guests' / name)
    complete = (error is None and captured is not None
                and roles_complete(deps, cell, row, require_success=False))
    outcome = dict(schema=SCHEMA, row=row, finished_ns=time.time_ns(), error=error, captured=captured,
                   intent_ns=read(cell / 'intent.json')['started_ns'],
                   files=evidence_files(deps, cell, *folders))
    path = cell / 'result.json'
    save(path, outcome)
    return dict(case=name, path=str(path.relative_to(raw)), sha256=digest(path), complete=complete)


def collect_epoch(deps, run, plan, plan_sha, deployment, rows, outcomes):
    remote, cfg, study = deps.R, deps.C, deps.S
    first = rows[0]
    mode, epoch = first['mode'], first['epoch']
    epoch_dir = run / 'epochs' / (epoch or first['case'])
    epoch_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    assert_idle(deps, epoch_dir / 'inventory-before.json')
    guard(remote.LAUNCH_AT, remote.STOP_AT, BG_SECS + 25 if epoch is None else SERVICE_LIMIT + 15)
    verify_stage(deps, run.parent, deployment)
    completed = []
    service_files = {}
    try:
        with cfg.phase(mode) as proof:
            if epoch is None:
                row = first
                cell = begin_cell(run, row, plan_sha)
                try:
                    scheduler = scheduler_snapshot(deps, cell / 'ias-before.json', mode, deployment)
                    guard(remote.LAUNCH_AT, remote.STOP_AT, BG_SECS + 25)
                    study.verified_den(row['case'], mode)
                    guest = verify_guest(deps, row, scheduler)
                    need(guest['verified']['verified_bytes'] > 0, 'dedicated guest produced no useful work')
                    need(scheduler == scheduler_snapshot(deps, cell / 'ias-after.json', mode, deployment),
                         'scheduler changed over dedicated guest')
                except Exception as exc:
                    outcomes.append(record_cell(deps, cell, row, None, str(exc)))
                    raise
                outcomes.append(record_cell(deps, cell, row, dict(guest=guest, scheduler=scheduler)))
            else:
                guard(remote.LAUNCH_AT, remote.STOP_AT, SERVICE_LIMIT + 15)
                with remote.service('junction', epoch, PORT, seconds=SERVICE_LIMIT, junction_profile=mode) as ep:
                    for row in rows:
                        cell = begin_cell(run, row, plan_sha)
                        captured = None
                        try:
                            verify_sources(run.parent, deployment)
                            actor = deployment['actor']
                            need(remote.get(remote.server, ['sha256sum', actor['path']]).split()[0]
                                 == actor['sha256'], 'staged actor source changed')
                            scheduler = scheduler_snapshot(deps, cell / 'ias-before.json', mode, deployment)
                            save(cell / 'scheduler.json', scheduler)
                            bind_scheduler(read(ep / 'verified-server.json')['phase'], scheduler)
                            captured = capture_cache(deps, row, cell, ep, scheduler, plan, deployment)
                            need(scheduler == scheduler_snapshot(deps, cell / 'ias-after.json', mode, deployment),
                                 'scheduler changed over measured cell')
                        except Exception as exc:
                            completed.append((row, cell, captured, str(exc)))
                            raise
                        completed.append((row, cell, captured, None))
        if proof:
            save(epoch_dir / 'phase-proof.json', proof)
    finally:
        if epoch:
            service_files = evidence_files(deps, remote.raw / 'services' / epoch)
        try:
            assert_idle(deps, epoch_dir / 'inventory-after.json')
        finally:
            for row, cell, captured, error in completed:
                if error is None:
                    try:
                        scheduler = read(cell / 'scheduler.json')
                        captured.update(compare_cache(deps, row, cell, captured, scheduler))
                    except (ValueError, OSError, KeyError) as exc:
                        error = str(exc)
                outcomes.append(record_cell(deps, cell, row, captured, error))
            if mode == 'shared' and (epoch_dir / 'phase-proof.json').is_file():
                name = read(epoch_dir / 'phase-proof.json')['mapping']
                need(re.fullmatch(r'shared-live-mapping-[0-9]+[.]json', name) is not None,
                     'unexpected scheduler placement proof path')
                mapping = deps.C.OUT / name
                service_files[str(mapping.relative_to(remote.raw))] = digest(mapping)
            save(epoch_dir / 'result.json', dict(schema=SCHEMA, mode=mode, epoch=epoch,
                                                 files=service_files, finished_ns=time.time_ns()))


def manifest_pins(deps, run, *, verify=False):
    pins = evidence_files(deps, run)
    for path in sorted((run / 'cells').glob('*/result.json')) + sorted((run / 'epochs').glob('*/result.json')):
        for name, sha in read(path)['files'].items():
            if verify:
                relative = Path(name)
                source = deps.R.raw / relative
                need(not relative.is_absolute() and '..' not in relative.parts and not source.is_symlink()
                     and valid_sha(sha) and digest(source) == sha, 'pilot evidence changed: ' + name)
            pins[name] = sha
    return pins


def verify_pilot_manifest(deps, folder, plan, plan_sha, manifest):
    run = folder / 'pilot'
    need(manifest['schema'] == SCHEMA and manifest['stage'] == 'pilot' and manifest['complete'] is True
         and manifest['error'] is None and manifest['plan_sha256'] == plan_sha,
         'pilot manifest is incomplete or differs from its plan')
    expected = [row['case'] for row in plan['rows']]
    outcomes = manifest['outcomes']
    need([row['case'] for row in outcomes] == expected, 'pilot manifest differs from frozen order')
    for item, row in zip(outcomes, plan['rows'], strict=True):
        cell = run / 'cells' / row['case']
        path = cell / 'result.json'
        result = read(path)
        need(item['complete'] is True and item['path'] == str(path.relative_to(deps.R.raw))
             and item['sha256'] == digest(path)
             and result['row'] == row and result['error'] is None
             and roles_complete(deps, cell, row), 'incomplete pilot cell or actor role')
        captured = result['captured']
        required = []
        if row['epoch'] is not None:
            required += ['capacity/' + row['case'] + '/' + name for name in
                         ('trial.json', '0.tsv', '0.csv', 'digests.json', 'counts.json', 'group-result.json', 'analysis.json')]
            required += ['services/' + row['epoch'] + '/' + name for name in
                         ('host.tar.gz', 'verified-server.json', 'controller-end.json')]
            need(captured['counts_ok'] is True and captured['client']['raw']['rows'] == RATE * SECS,
                 'pilot lacks complete witnessed cache replies')
        if row['role'] != 'alone':
            required += ['ias/guests/' + row['case'] + '/' + name for name in ('evidence.tar.gz', 'command.json', 'exit.json')]
            need(captured['guest']['verified']['verified_bytes'] > 0, 'pilot requires positive verified guest work')
        if row['mode'] == 'shared':
            name = read(run / 'epochs' / row['epoch'] / 'phase-proof.json')['mapping']
            need(re.fullmatch(r'shared-live-mapping-[0-9]+[.]json', name) is not None, 'missing placement mapping')
            required.append('junction-focus/' + name)
        need(all(valid_sha(manifest['files'].get(name)) for name in required), 'missing planned role files')
        # The lead independently replays raw actor and cache/guest chronology before issuing the dated admission.
        # Pilot latency and throughput estimates do not select outcomes for held confirmation.
    pins = manifest['files']
    need(pins == manifest_pins(deps, run, verify=True), 'pilot manifest omits evidence or has changed')


def check_admission(admission, pilot_plan_sha, manifest_sha, held_plan_sha, finished_ns, now_ns):
    expected = dict(schema=SCHEMA, passed=True, pilot_plan_sha256=pilot_plan_sha,
                    pilot_manifest_sha256=manifest_sha, held_plan_sha256=held_plan_sha)
    need(type(admission) is dict and set(admission) == {*expected, 'admitted_ns'}
         and all(type(admission[key]) is type(value) and admission[key] == value
                 for key, value in expected.items())
         and type(admission['admitted_ns']) is int
         and finished_ns < admission['admitted_ns'] <= now_ns,
         'held requires a prospective, hash-bound passing pilot admission')


def acquire(deps, stage_name, held_stamp, expected_plan_sha):
    remote = deps.R
    folder = directory_for(deps, held_stamp)
    deployment_path = folder / 'deployment.json'
    deployment = read(deployment_path)
    deployment_sha = digest(deployment_path)
    schedule_pins = schedules_for(deps)
    plans = {}
    for name in SEEDS:
        path = folder / (name + '-plan.json')
        plan, sha = read(path), digest(path)
        check_plan(plan, name, deployment, deployment_sha, schedule_pins)
        plans[name] = plan, sha
    plan, plan_sha = plans[stage_name]
    need(valid_sha(expected_plan_sha) and plan_sha == expected_plan_sha
         and deployment['stamps']['held'] == held_stamp
         and (deployment['launch_cutoff'], deployment['stop_cutoff']) == (remote.LAUNCH_AT, remote.STOP_AT),
         'wrong plan digest, stamp, or cutoffs')
    admission_sha = None
    if stage_name == 'held':
        pilot, pilot_sha = plans['pilot']
        manifest_path = folder / 'pilot-manifest.json'
        manifest = read(manifest_path)
        admission_path = folder / 'pilot-admission.json'
        check_admission(read(admission_path), pilot_sha, digest(manifest_path), plan_sha,
                        manifest['finished_ns'], time.time_ns())
        verify_pilot_manifest(deps, folder, pilot, pilot_sha, manifest)
        admission_sha = digest(admission_path)
    remote.check_live()
    run = folder / stage_name
    run.mkdir(mode=0o700, exist_ok=False)
    started = time.time_ns()
    outcomes = []
    error = None
    try:
        os.environ.update(JUNCTION_WORKER_OUTPUT='file', JUNCTION_BE_QDELAY='1')
        assert_idle(deps, run / 'inventory-before.json')
        for _, batch in groupby(plan['rows'], lambda row: row['epoch'] or row['case']):
            collect_epoch(deps, run, plan, plan_sha, deployment, list(batch), outcomes)
    except BaseException as exc:
        error = f'{type(exc).__name__}: {exc}'
        raise
    finally:
        try:
            assert_idle(deps, run / 'inventory-after.json')
        except Exception as exc:
            error = f'{error}; final inventory: {exc}' if error else str(exc)
        manifest = dict(schema=SCHEMA, stage=stage_name, plan_sha256=plan_sha,
                        admission_sha256=admission_sha, started_ns=started, finished_ns=time.time_ns(),
                        complete=error is None and len(outcomes) == len(plan['rows'])
                        and all(row['complete'] for row in outcomes),
                        outcomes=outcomes, error=error, files=manifest_pins(deps, run))
        path = folder / (stage_name + '-manifest.json')
        save(path, manifest)
        print(json.dumps(dict(action=stage_name, complete=manifest['complete'], error=error,
                              acquired=len(outcomes), planned=len(plan['rows']),
                              manifest=str(path), manifest_sha256=digest(path)), sort_keys=True), flush=True)
    return 0 if manifest['complete'] else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action', required=True)
    staging = actions.add_parser('stage')
    staging.add_argument('pilot_stamp')
    staging.add_argument('held_stamp')
    for name in SEEDS:
        command = actions.add_parser(name)
        command.add_argument('held_stamp')
        command.add_argument('--plan-sha256', required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == 'stage':
            stamp(args.pilot_stamp, 'pilot')
            stamp(args.held_stamp, 'held')
            need(ACTOR.is_file(), 'tenant_actor.py must already be supplied by the lead')
            print(json.dumps(stage(dependencies(), args.pilot_stamp, args.held_stamp), sort_keys=True))
            return 0
        stamp(args.held_stamp, 'held')
        need(valid_sha(args.plan_sha256), 'expected a plan SHA-256')
        return acquire(dependencies(), args.action, args.held_stamp, args.plan_sha256)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, RuntimeError) as exc:
        print(json.dumps(dict(action=args.action, error=str(exc)), sort_keys=True), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

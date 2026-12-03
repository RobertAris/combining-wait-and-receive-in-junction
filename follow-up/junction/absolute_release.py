"""Acquire or independently replay the five-pair absolute CPU reservation experiment.

Run and resume use the existing physical campaign checkout. Replay accepts an
archived raw tree and performs no remote operations. Preserve the printed plan
SHA-256 outside the run directory for independent replay.
"""

import argparse
import base64
import builtins
import csv
from fractions import Fraction
import hashlib
import itertools
import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
import types

HERE = Path(__file__).resolve().parent
DEFAULT_RAW = HERE.parents[1] / 'artifacts/extension-2026-12-02/burst'
WITNESS_SHA = 'b177318eebe82e0c1db69ce58ea60e8bfd053c5771c4bc5bbe905620b9a9d48f'
CAL_SHA = 'fb209e43189a4ee9c3c1790d1874a46e74b36dc75e2535af57b1f1ebf1644b24'
METHOD_SHA = '21f7cb8e6db6b1f404bab0743b7082a11d6c99d6beab968cebf35874cccbcb60'
HISTORICAL_PEAK_MIB_S = 166.13826852599357
REMOTE_SHA = '28d59565f20d82dbb54121a0905f0e04ce5eca72709e90b7130807dcae745307'
CAPACITY_SHA = '537dc4ea9a6d155e3618ba76eb8a1356e699f20c872105fcef9d78e150b65077'
STUDY_SHA = 'f241dcd1b280189185973382aeb68a5c576104d12ac7107f9eb659becfdab3a4'
GUEST_SHA = '51f74a520b1664d8544dac62d5f36cfcbdcfc47128e1ba509abcfbd362973412'
CONFIGS_SHA = 'b4ffa60b509f17a50eeef0e564427c39747ec903c94cf625d86850d955082b7a'
SCANNER_SHA = 'ac1bc551d4387da19a055b9bc09052b90f262a5f47bc0cfa77fad7d45f09e8bc'
MODES = ('stockmask', 'twocore')
SEEDS = tuple(range(79911, 79916))
PREFIX = 'jf-absolute'
REMOTE_NATIVE = 'absolute-release'
ERRORS = (ValueError, OSError, RuntimeError, KeyError, TypeError, IndexError,
          AssertionError, subprocess.SubprocessError, tarfile.TarError)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def replace(source, old, new):
    require(source.count(old) == 1, f'reviewed source anchor drift: {old[:90]}')
    return source.replace(old, new, 1)


def publish_json(path, value):
    """Publish a complete receipt without replacing any existing evidence."""
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent) as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
        os.link(stream.name, path)


def names(mode, block):
    require(mode in MODES and type(block) is int and 1 <= block <= len(SEEDS), 'invalid arm identity')
    epoch = f'{PREFIX}-{mode}-b{block}'
    return dict(epoch=epoch, **{role: f'{epoch}-{role}' for role in ('host', 'guest', 'alone', 'co')})


def order():
    return [(block, mode) for block in range(1, len(SEEDS) + 1)
            for mode in (MODES if block % 2 else reversed(MODES))]


def witness_source(source):
    # The SHA guard fixes the reviewed acquisition, byte proof and cache gates.
    # These edits change experiment scope and expose verified replay observations.
    edits = (
        ('SEEDS = (79701, 79702, 79703)', f'SEEDS = {SEEDS!r}'),
        ("r'jf-wit-(twocore|stockmask)-b[1-3]-(host|co)'",
         f"r'{PREFIX}-(twocore|stockmask)-b[1-5]-(host|co)'"),
        ("r'jf-wit-'+MODE+r'-b[1-3]-(host|co)'",
         f"r'{PREFIX}-'+MODE+r'-b[1-5]-(host|co)'"),
        ("BASE/'two-witness'/a.name", f"BASE/'{REMOTE_NATIVE}'/a.name"),
        ("svcroot+'/two-witness/'+name", f"svcroot+'/{REMOTE_NATIVE}/'+name"),
        ("    directory.mkdir(mode=0o700, exist_ok=False)\n    roles", "    roles"),
        ("save_json(directory/'closure.json', dict(plan_sha256=file_sha(run_dir/'plan.json'),",
         "save_json(directory/'closure.json', dict(plan_sha256=file_sha(run_dir/'plan.json'),\n"
         "                                            closed_ns=time.time_ns(),"),
        ("        with phase(mode):\n            state",
         "        prior_logs = absolute_before_logs() if mode == 'stockmask' else None\n        with phase(mode):\n            absolute_fresh(raw, pair)\n            state"),
        ("            if block % 2:\n                dedicated('host')",
         """            if mode == 'stockmask':
                absolute_capture_affinity(directory, state, plan['scheduler'], prior_logs)
            if block % 2:
                dedicated('host')"""),
        ("(block_dir, ('startup.json', 'teardown.json', 'timeline.json'))",
         "(block_dir, ('startup.json', 'teardown.json', 'timeline.json', 'attempt.json') +\n"
         "                   (('stock-affinity.json',) if '-stockmask-' in pair['epoch'] else ()))"),
        ("        clock[role] = dict(rec, end_ns=rows['max_completion_ns'])",
         """        clock[role] = dict(rec, end_ns=rows['max_completion_ns'],
                           server_outer_ns=absolute_cache_envelope(folder, rec, rows))"""),
        ("        results[role] = dict(full=r, pacing={}, overlap={})",
         """        results[role] = dict(full=r, pacing={}, overlap={},
                             full_pacing_counts=dict(first=rows['first_rows'],
                                 release=rows['first_release_within_10us'],
                                 write=rows['first_write_within_10us']))"""),
        ("    common = joint_progress(guest, host, analysis['common_server_window_ns'])\n"
         "    intersection = common.copy()", """    errors = {}
    try:
        common = joint_progress(guest, host, analysis['common_server_window_ns'])
    except ValueError as exc:
        errors['simultaneous'] = str(exc)
        common = None"""),
        ("                    if window else intersection)\n"
         "        subset = detail(d['co'], d['alone'], evidence)\n"
         "        writes = first_writes(d['co'], d['alone'], evidence)",
         """                    if window else common)
        if evidence is None:
            continue
        try:
            subset = detail(d['co'], d['alone'], evidence)
            writes = first_writes(d['co'], d['alone'], evidence)
        except ValueError as exc:
            errors[label] = str(exc)
            continue"""),
        ("    qualifies = all(r['full']['gate']", "    qualifies = not errors and all(r['full']['gate']"),
        ("return dict(qualifies=qualifies, arms=results, simultaneous=common)",
         """return dict(qualifies=qualifies, arms=results, simultaneous=common, errors=errors,
                acquisition_clock=clock)"""),
        ("        reference_max = max(r['mib_s'] for r in plan['plan_authority']['stock_co'])",
         """        reference_max = absolute_reference_rate(plan['plan_authority'])
        status['server_intervals'] = dict(services, host=[h_ref.start, h_ref.end],
                                          guest=[g_ref.start, g_ref.end])
        require(h_sched['cgroup']['path'] == topology['group']['path'] and
                h_sched['cgroup']['inode'] == topology['group']['inode'] and
                all(cpu_list(h_sched['siblings'][cpu]) == set(cache['scheduler']['siblings'][cpu])
                    for cpu in ('3', '4')),
                'native and Junction cgroup or physical sibling evidence disagree')
        status['workers'] = dict(host=absolute_work(h), guest=absolute_work(g),
                                 host_reference=absolute_work(h_ref), guest_reference=absolute_work(g_ref))
        status['scheduler_invocation'] = h_sched['systemd']['InvocationID']
        status['scheduler_server_start_ns'] = int(h_sched['systemd']['ExecMainStartTimestampMonotonic']) * 1000
        status['siblings'] = h_sched['siblings']"""),
        ("max_held_stock_co_mib_s=reference_max", "max_cal_stock_co_mib_s=reference_max"),
        ("('guest retention', guest_ok)", "('absolute guest floor', guest_ok)"),
    )
    for old, new in edits:
        source = replace(source, old, new)
    return source


class Evidence:
    """Load witness and dependencies privately, with an offline raw-tree binding."""

    def __init__(self, raw, *, live=False):
        self.raw = raw
        self.live = live
        self.modules = {}
        self.package = f'_absolute_release_{next(_SESSION_IDS)}'
        self.builtins = dict(vars(builtins), __import__=self.import_module)
        self.witness = self.load('two_witness')

    def import_module(self, name, globals=None, locals=None, fromlist=(), level=0):
        if not level and re.fullmatch(r'[a-z][a-z0-9_]*', name) and self.source_path(name):
            return self.load(name)
        return builtins.__import__(name, globals, locals, fromlist, level)

    @staticmethod
    def source_path(name):
        return next((p for root in (HERE, HERE.parent/'ias', HERE.parent/'burst')
                     if (p := root/(name+'.py')).is_file()), None)

    def load(self, name):
        if name in self.modules:
            return self.modules[name]
        path = self.source_path(name)
        require(path is not None, f'missing checkout source: {name}.py')
        data = path.read_bytes()
        pins = {'two_witness': WITNESS_SHA, 'two_study': STUDY_SHA, 'capacity_trial': CAPACITY_SHA,
                'remote_trial': REMOTE_SHA, 'guest_worker': GUEST_SHA, 'configs': CONFIGS_SHA,
                'stack_period': SCANNER_SHA}
        require(name not in pins or hashlib.sha256(data).hexdigest() == pins[name],
                f'{name} source SHA-256 changed')
        source = data.decode()
        module = types.ModuleType(f'{self.package}.{name}')
        module.__file__ = str(path)
        module.__dict__['__builtins__'] = self.builtins
        if name == 'remote_trial' and not self.live:
            # Only the static metadata used by offline verifiers is needed.
            # Remote entry points are disabled even if a caller invokes one.
            native = self.load('native_control')
            source = replace(source, 'raw = ops.parent / \'burst\'', 'raw = offline_raw')
            source = replace(source, """with regular(ops / 'current-placement.json') as receipt:
    placement = json.load(receipt)""", 'placement = offline_placement')
            module.offline_raw = self.raw
            module.offline_placement = {
                'server': dict(root=str(native.ROOT), bdf='0000:41:00.0',
                               boot=native.BOOT, logical_interface='unused-offline'),
                'client': dict(root='/offline-client', boot='02ba7db3-2e78-4005-91de-e9711f73217c'),
            }
        if name == 'two_witness':
            source = witness_source(source)
        if name == 'capacity_trial' and self.live:
            source = replace(source, 'from stack_period import period,policy',
                             'from stack_period import period,policy\n'
                             'from remote_trial import run_single, LAUNCH_AT, STOP_AT')
            source = replace(source, 'with extra, (folder/\'client.log\').open(\'x\') as log:',
                             """argv = ['python3', '-c', run_single, client['boot'],
                        LAUNCH_AT, STOP_AT, seconds+38, *argv]
                with extra, (folder/'client.log').open('x') as log:""")
        self.modules[name] = sys.modules[module.__name__] = module
        search_path = sys.path[:]
        try:
            exec(compile(source, str(path), 'exec'), module.__dict__)
        finally:
            sys.path[:] = search_path
        if name == 'two_witness':
            module.names = names
            module.guest_retains = guest_passes
            module.absolute_fresh = self.fresh
            module.absolute_before_logs = self.before_logs
            module.absolute_capture_affinity = self.capture_affinity
            module.absolute_reference_rate = reference_rate
            module.absolute_work = work_record
            module.absolute_cache_envelope = self.cache_envelope
        if name == 'remote_trial':
            require(module.raw == self.raw, 'live acquisition requires the original campaign raw tree')
            if not self.live:
                for fn in ('ssh', 'get', 'put', 'check_live'):
                    setattr(module, fn, offline_only)
        return module

    def cache_envelope(self, folder, receipt, rows):
        clock = self.load('capacity_analysis')
        trial = self.witness.read_json(folder/'trial.json')
        phases, gap = clock.read_clock(trial['clock'])
        start = min(receipt['origin_ns'], rows['first_release_ns'])
        end = rows['max_completion_ns']
        return [clock.map_endpoint(start, 'before', phases, gap, 'absolute first release')[0],
                clock.map_endpoint(end, 'after', phases, gap, 'absolute last completion')[1]]

    def fresh(self, raw, pair):
        remote = self.load('remote_trial')
        for location in (raw/'services'/pair['epoch'], *(raw/'capacity'/pair[r] for r in ('alone', 'co')),
                         *(raw/'ias/guests'/pair[r] for r in ('guest', 'co'))):
            require(not location.exists() and not location.is_symlink(), f'existing local evidence: {location}')
        script = """import sys
from pathlib import Path
base=Path(sys.argv[1])
for item in sys.argv[2:]:
 p=base/item
 if p.exists() or p.is_symlink():raise ValueError('existing remote evidence: '+item)
"""
        remote.get(remote.server, ['sudo', '-n', 'python3', '-c', script, remote.svcroot,
                                  'services/'+pair['epoch'], 'ias/'+pair['guest'], 'ias/'+pair['co'],
                                  REMOTE_NATIVE+'/'+pair['host'], REMOTE_NATIVE+'/'+pair['co']])
        remote.get(remote.client, ['python3', '-c', script, remote.clroot, 'runs/'+pair['co'],
                                  'runs/'+pair['alone'], 'schedules/'+pair['co']+'.json',
                                  'schedules/'+pair['alone']+'.json'])

    def before_logs(self):
        w = self.witness
        remote = self.load('remote_trial')
        parent = str(w.ROOT/'evidence')
        script = """from pathlib import Path
import json,sys,time
p=Path(sys.argv[1])
assert p.resolve(strict=True)==p
print(json.dumps(dict(boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),parent=str(p),
                      names=sorted(x.name for x in p.glob('scheduler-*.log')),host_ns=time.monotonic_ns())))"""
        return json.loads(remote.get(remote.server,['python3','-c',script,parent]), object_pairs_hook=w.unique_object)

    def capture_affinity(self, directory, state, spec, prior_logs):
        w = self.witness
        remote = self.load('remote_trial')
        unit = w.startup_argv(state, spec)
        args = affinity_command(w.BOOT, unit, int(state['pid']))
        output = remote.get(remote.server, args)
        rows = [json.loads(line, object_pairs_hook=w.unique_object) for line in output.splitlines()]
        proof = None
        if isinstance(state.get('log'), str) and state['log'].startswith(str(w.ROOT)+'/'):
            cmd = ['sudo', '-n', 'python3', '-c', READ_STARTUP_LOG, str(int(state['pid'])),
                   str(int(state['start_ticks'])), state['log'], spec['argv'][0]]
            proof = json.loads(remote.get(remote.server, cmd), object_pairs_hook=w.unique_object)
        w.save_json(directory/'stock-affinity.json', dict(command=args, rows=rows, startup_log=proof, before=prior_logs))


_SESSION_IDS = itertools.count()

READ_STARTUP_LOG = """import base64,json,os,stat,sys,time
from pathlib import Path
pid,ticks,name,exe=sys.argv[1:]
proc=Path('/proc')/pid
def identity():
 return ((proc/'stat').read_text().rsplit(')',1)[1].split()[19],
         (proc/'exe').readlink())
expected=(ticks,Path(exe))
if identity()!=expected:raise ValueError('wrong scheduler for startup log')
out=None
for descriptor in ('1','2'):
 fd=proc/'fd'/descriptor
 if os.readlink(fd)!=name:continue
 with os.fdopen(os.open(fd,os.O_RDONLY|os.O_NONBLOCK),'rb') as log:
  info=os.fstat(log.fileno())
  if not stat.S_ISREG(info.st_mode) or not os.path.samestat(info,Path(name).stat()):
   raise ValueError('startup log does not match live descriptor')
  data=log.read(262145)
 if len(data)>262144:raise ValueError('startup log exceeds capture limit')
 out=dict(path=name,fd=int(descriptor),device=info.st_dev,inode=info.st_ino,pid=int(pid),
          ticks=int(ticks),exe=exe,host_ns=time.monotonic_ns(),
          boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
          data_b64=base64.b64encode(data).decode('ascii'))
 break
if identity()!=expected:raise ValueError('scheduler changed during startup log capture')
print(json.dumps(out))
"""


def affinity_command(boot, unit, pid):
    return ['sudo', '-n', 'journalctl', '--no-pager', '--boot', boot.replace('-', ''),
            '--unit', unit, '--output=json', '--lines=200', f'_PID={pid}']


def is_control_rejection(message):
    # This exact pinned Caladan control.c diagnostic names the failed role and CPU.
    return isinstance(message,str) and re.search(
        r'\bcontrol:[ \t]+failed to pin control thread to core 2\s*$', message) is not None


def offline_only(*args, **kwargs):
    raise RuntimeError('remote operation unavailable during replay')


def work_record(work):
    return dict(bytes=work.rows[-1][3], span_ns=work.end - work.start)


def work_rate(record):
    require(all(type(record[k]) is int and record[k] > 0 for k in ('bytes', 'span_ns')),
            'invalid historical or trial work accounting')
    return Fraction(record['bytes'] * 10**9, record['span_ns'] * 2**20)


def peak_reference(authority):
    return max(work_rate(row) for row in authority['stock_co'])


def reference_rate(authority):
    return float(peak_reference(authority))


def guest_passes(authority, work):
    return 100 * work_rate(work_record(work)) >= 95 * peak_reference(authority)


def calibration(evidence):
    """Derive authority from the closed negative calibration and all raw stock co-runs."""
    w = evidence.witness
    raw = evidence.raw
    study = evidence.load('two_study')
    folder = study.FOLDER
    files = ('cal-decision.json', 'cal-plan.json', 'cal-cells.json', 'cal-cells.csv')
    pins = {name: digest(folder/name) for name in files}
    require(pins['cal-decision.json'] == CAL_SHA, 'calibration decision SHA-256 changed')
    decision = w.read_json(folder/'cal-decision.json')
    seal = w.read_json(folder/'cal-plan.json')
    modes = seal['contract']['modes']
    qualifying = decision['qualifying_modes']
    require(decision['stage'] == 'cal' and decision['requires_independent_cpu2_witness'] is True and
            qualifying == {mode: False for mode in MODES} and
            modes in (['hw50', 'twocore', 'stockmask'], ['hw50', 'stockmask', 'twocore']) and
            seal['contract'] == study.contract('cal', modes),
            'calibration does not seal both profiles and the negative relative decision')

    profiles = {}
    for mode in MODES:
        name = mode+'-profile.json'
        data = (folder/name).read_bytes()
        pins[name] = hashlib.sha256(data).hexdigest()
        profiles[mode] = w.validate_profile(mode, json.loads(data, object_pairs_hook=w.unique_object))
        admission_name = mode+'-admission.json'
        pins[admission_name] = digest(folder/admission_name)
        a = w.read_json(folder/admission_name)
        require(a['mode'] == mode and a['passed'] is True and a['profile_sha'] == pins[name] ==
                seal['contract']['inputs'][mode] and
                0 < a['started_ns'] < a['finished_ns'] < seal['sealed_ns'],
                f'missing prior positive admission for the sealed {mode} profile')

    gates = decision['gates']
    cursor = seal['sealed_ns']
    require(type(cursor) is int and 0 < cursor < w.LAUNCH_NS, 'calibration seal time')
    cells, stock = [], []
    for block, (seed, modes) in enumerate(zip(seal['contract']['seeds'], seal['contract']['order'], strict=True), 1):
        for mode in modes:
            epoch = f'jf-twocal-b{block}-{mode}'
            name = epoch+'.json'
            pins[name] = digest(folder/name)
            cell = w.read_json(folder/name)
            require(cell['plan_sha'] == pins['cal-plan.json'] and
                    cursor < cell['started'] < cell['finished'] < w.LAUNCH_NS,
                    'unordered or stale historical calibration acquisition')
            cursor = cell['finished']
            expected = []
            for co in ((False, True) if block % 2 else (True, False)):
                case = epoch+('-co' if co else '-alone')
                row = dict(case=case, epoch=epoch, co=co, stage='cal', block=block, mode=mode,
                           treatment=mode, rate=w.RATE, seed=seed, ded=epoch+'-ded',
                           be_delay=1, output='file', plan_sha256=pins['cal-plan.json'])
                require(type(gates[case]) is bool and (mode == 'hw50' or gates[case]),
                        'candidate calibration failed a cache gate')
                expected.append(row)
                if mode == 'hw50' and co:
                    stock.append(row)
            require(cell['rows'] == expected, 'calibration acquisition scope or row ordering changed')
            cells.extend(expected)
    require(len(stock) == 3 and w.read_json(folder/'cal-cells.json') == cells and
            gates.keys() == {row['case'] for row in cells} and
            [gates[r['case']] for r in stock] == [True, False, True],
            'historical cells or failing block-2 cache gate changed')

    with (folder/'cal-cells.csv').open(newline='') as stream:
        rows = list(csv.DictReader(stream))
    require(len(rows) == len(cells) and {r['case'] for r in rows} == gates.keys(),
            'calibration CSV cell inventory changed')
    csv_by_case = {r['case']: r for r in rows}
    runtime_digest = w.read_json(raw/'server-software.json')[w.RUNTIME]
    references = []
    last_client_ns = 0
    worker = evidence.load('worker_profiles')
    custody = evidence.load('held_custody')
    for row in stock:
        name = row['case']
        directory = raw/'ias/guests'/name
        work, scheduler, _ = w.guest_evidence(directory, name, 'guest_file_hw_1.py',
                                              evidence.load('configs').expected('hw'), w.STOCK,
                                              mode='hw50', runtime_digest=runtime_digest)
        worker.verify_config(name, 'hw50', 'file', 1)
        capacity = raw/'capacity'/name
        service = raw/'services'/row['epoch']
        receipt = custody._check_receipts(capacity, row['seed'])
        schedule_digest = w.schedule_hash(row['seed'])
        rows = custody._check_raw(capacity, receipt['origin_ns'], schedule_digest)
        require(receipt['schedule_sha256'] == schedule_digest and
                rows['rows'] == w.RATE * w.SERVICE_SECONDS and
                last_client_ns < receipt['origin_ns'] < rows['max_completion_ns'],
                f'{name} historical calibration schedule or chronology changed')
        last_client_ns = rows['max_completion_ns']
        evidence.load('study').audit(row)
        bounds = w.read_json(capacity/'analysis.json')['common_server_window_ns']
        foreground = w.read_json(service/'verified-server.json')
        require(bounds[0] < work.start < work.end < bounds[1] and
                foreground['phase']['iokernel']['pid'] == scheduler[0] and
                foreground['phase']['iokernel']['sha256'] == w.STOCK,
                f'{name} historical guest does not belong to the stock cache co-run')
        csv_row = csv_by_case[name]
        require(all(csv_row[k] == str(row[k]) for k in
                    ('case', 'mode', 'epoch', 'block', 'co', 'seed', 'rate', 'plan_sha256')) and
                float(csv_row['worker_mib_s']) == work.mib_s,
                f'{name} calibration CSV rate or scope differs from the verified guest')
        references.append(dict(case=name, cache_passed=gates[name], **work_record(work),
                               protected_first_p99_us=float(csv_row['subset_first_p99_us']),
                               files={str((folder/p).relative_to(raw)): digest(folder/p)
                                      for folder, files in ((directory, w.GUEST_FILES),
                                                            (capacity, w.CACHE_FILES),
                                                            (service, w.SERVICE_FILES))
                                      for p in files}))
    authority = dict(files=pins, stock_co=references, calibration_closed_ns=cursor)
    require(abs(reference_rate(authority) - HISTORICAL_PEAK_MIB_S) <= 1e-9 and
            references[1]['protected_first_p99_us'] == 200.525,
            'historical peak rate or frozen block-2 protected p99 changed')
    return authority, profiles


def prospective(evidence, overlays):
    w = evidence.witness
    method = digest(HERE/'absolute-release.md')
    require(method == METHOD_SHA, 'frozen absolute release method changed')
    authority, profiles = calibration(evidence)
    require(overlays.keys() == profiles.keys(), 'both deployment overlays are required')
    plans, scripts = {}, {}
    for mode, profile in profiles.items():
        overlay = overlays[mode]
        w.staged_names(overlay, profile)
        source = w.native_derivative((HERE/'native_control.py').read_bytes(), mode, profile)
        sha = w.sha(source)
        # This basename is recognized by the shared exclusive-period scanner.
        script = f'witness_{mode}_{sha[:16]}.py'
        plans[mode] = dict(mode=mode, scheduler=profile, overlay=overlay,
                           native_script=script, native_sha256=sha)
        scripts[mode] = source

    schedule_hashes = {str(seed): w.schedule_hash(seed) for seed in SEEDS}
    arms = [dict(block=block, mode=mode, seed=SEEDS[block-1], cases=names(mode, block),
                 roles=list(w.ordered_roles(block))) for block, mode in order()]
    raw = evidence.raw
    specification = dict(
        schema=1, study='absolute-release', method_sha256=method, witness_sha256=WITNESS_SHA,
        driver_sha256=digest(Path(__file__)), remote_source_sha256=REMOTE_SHA,
        scanner_sha256=SCANNER_SHA, configs_sha256=CONFIGS_SHA,
        native_source_sha256=w.NATIVE_SHA, cal_study_sha256=STUDY_SHA,
        guest_source_sha256=GUEST_SHA, client_driver_sha256=CAPACITY_SHA,
        launch_cutoff_ns=w.LAUNCH_NS, stop_cutoff_ns=w.STOP_NS,
        rate=w.RATE, cache_seconds=w.SERVICE_SECONDS, worker_seconds=w.SECONDS,
        retention_percent=95, plan_authority=authority, deployments=plans,
        schedules=schedule_hashes, acquisition_order=arms,
        software={name: digest(raw/name) for name in ('server-software.json', 'client-software.json')})
    return specification, scripts


def verify_deployment(evidence, run_dir, plan, scripts):
    w = evidence.witness
    raw = evidence.raw
    runtime = w.read_json(raw/'server-software.json')[w.RUNTIME]
    plan_hash = digest(run_dir/'plan.json')
    plans = {}
    for mode in MODES:
        folder = run_dir/mode
        spec = plan['deployments'][mode]
        deployment = plan['deployed_files'][mode]
        overlay = spec['overlay']
        w.check_deployment(deployment, overlay, spec['scheduler'])
        require((folder/spec['native_script']).read_bytes() == scripts[mode],
                f'{mode} native derivative differs from the sealed implementation')
        for basename in ('software.json', overlay):
            require(digest(folder/basename) == deployment[basename],
                    f'{mode} sealed manifest SHA-256 changed: {basename}')
        w.validate_overlay(w.read_json(folder/'software.json'), w.read_json(folder/overlay),
                           spec['scheduler'], runtime)
        mode_plan = dict(spec, deployment=deployment, plan_authority=plan['plan_authority'],
                         campaign_sha256=plan_hash)
        require(w.read_json(folder/'plan.json') == mode_plan, f'{mode} arm plan changed')
        plans[mode] = mode_plan
    return plans, runtime


def load_plan(evidence, run_dir, requested_sha):
    w = evidence.witness
    path = run_dir/'plan.json'
    require(isinstance(requested_sha, str) and w.DIGEST.fullmatch(requested_sha) and
            requested_sha == digest(path), 'external plan SHA-256 missing or mismatched')
    plan = w.read_json(path)
    sealed = plan['sealed_ns']
    overlays = {mode: plan['deployments'][mode]['overlay'] for mode in MODES}
    expected, scripts = prospective(evidence, overlays)
    require(plan == dict(expected, sealed_ns=sealed, deployed_files=plan['deployed_files']) and
            type(sealed) is int and expected['plan_authority']['calibration_closed_ns'] < sealed < w.LAUNCH_NS,
            'sealed absolute plan, calibration references, software or schedule changed')
    return plan, *verify_deployment(evidence, run_dir, plan, scripts)


def seal_plan(evidence, run_dir, overlays):
    w = evidence.witness
    plan, scripts = prospective(evidence, overlays)
    remote = evidence.load('remote_trial')
    remote.check_live()
    configs = evidence.load('configs')
    configs.idle()
    evidence.load('stack_period').guard_phase('linux')
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    deployment = {}
    for mode in MODES:
        folder = run_dir/mode
        folder.mkdir(mode=0o700)
        spec = plan['deployments'][mode]
        overlay = spec['overlay']
        pins = w.preflight(remote.get, overlay, spec['scheduler'])
        w.check_deployment(pins, overlay, spec['scheduler'])
        deployment[mode] = pins
        with (folder/spec['native_script']).open('xb') as stream:
            stream.write(scripts[mode])
        for basename in ('software.json', overlay):
            with (folder/basename).open('x') as stream:
                stream.write(remote.get(remote.server, ['cat', remote.svcroot+'/'+basename]))
            require(digest(folder/basename) == pins[basename], f'{mode} manifest changed during seal')
        w.validate_overlay(w.read_json(folder/'software.json'), w.read_json(folder/overlay),
                           spec['scheduler'], w.read_json(evidence.raw/'server-software.json')[w.RUNTIME])

    sealed = time.time_ns()
    require(plan['plan_authority']['calibration_closed_ns'] < sealed < w.LAUNCH_NS,
            'cannot seal before calibration closes or after the launch cutoff')
    plan.update(sealed_ns=sealed, deployed_files=deployment)
    # Bind mode plans to the complete campaign receipt published immediately after them.
    plan_data = json.dumps(plan, indent=2, allow_nan=False) + '\n'
    plan_hash = w.sha(plan_data.encode())
    for mode in MODES:
        publish_json(run_dir/mode/'plan.json',
                     dict(plan['deployments'][mode], deployment=deployment[mode],
                          plan_authority=plan['plan_authority'], campaign_sha256=plan_hash))
    publish_json(run_dir/'plan.json', plan)
    require(digest(run_dir/'plan.json') == plan_hash, 'published campaign plan differs')
    print(f'Absolute plan SHA-256 {plan_hash}', file=sys.stderr, flush=True)
    return plan_hash


def attempt_scope(arm, plan_hash, start):
    return dict(arm=arm, plan_sha256=plan_hash, start_ns=start)


def read_attempt(w, directory, arm, plan_hash, cursor):
    attempt = w.read_json(directory/'attempt.json')
    start = attempt['start_ns']
    require(attempt == attempt_scope(arm, plan_hash, start) and
            type(start) is int and cursor < start < w.LAUNCH_NS,
            'absolute controller arm identity, order or launch cutoff')
    return start


def read_outcome(w, directory, start):
    outcome = w.read_json(directory/'outcome.json')
    end = outcome['end_ns']
    require(type(end) is int and start < end < w.STOP_NS and
            outcome['attempt_sha256'] == digest(directory/'attempt.json'),
            'absolute controller arm closure or stop cutoff')
    if outcome['status'] == 'acquired':
        require(outcome['closure_sha256'] == digest(directory/'closure.json'),
                'absolute arm closure changed')
        closed = w.read_json(directory/'closure.json')['closed_ns']
        require(type(closed) is int and start < closed <= end, 'absolute arm closure time is unbound')
    else:
        require(outcome['status'] in ('failed', 'interrupted') and
                isinstance(outcome['error'], str) and bool(outcome['error']), 'invalid acquisition failure')
    return outcome


def recovered_closure(evidence,directory,arm,start):
    """Read-only acquisition outcome for an already closed and verified arm."""
    w=evidence.witness
    closure=w.read_json(directory/'closure.json')
    closed=closure['closed_ns']
    require(type(closed) is int and start < closed < w.STOP_NS and
            closure['plan_sha256']==digest(directory.parent/'plan.json') and
            closure['files']==w.evidence_hashes(evidence.raw,directory,arm['cases']),
            'interrupted arm closure or evidence changed')
    return dict(status='acquired',end_ns=closed,closure_sha256=digest(directory/'closure.json'),
                attempt_sha256=digest(directory/'attempt.json'))


def affinity_rejection(w, directory, status, spec):
    record = w.read_json(directory/'stock-affinity.json')
    state = w.read_json(directory/'startup.json')['state']
    unit = w.startup_argv(state, spec)
    pid = str(status['scheduler']['pid'])
    boot = w.BOOT.replace('-', '')
    command = affinity_command(w.BOOT, unit, status['scheduler']['pid'])
    require(record['command'] == command and isinstance(record['rows'], list),
            'stock affinity journal query scope')
    failed_control = []
    started = status['scheduler_server_start_ns']
    first_role = min(bounds[0] for bounds in status['server_intervals'].values())
    for row in record['rows']:
        message = row.get('MESSAGE')
        if is_control_rejection(message):
            require(row.get('_BOOT_ID') == boot and row.get('_SYSTEMD_UNIT') == unit and
                    row.get('_SYSTEMD_INVOCATION_ID') == status['scheduler_invocation'] and
                    row.get('_PID') == pid and row.get('_EXE') == spec['argv'][0] and
                    0 < started <= int(row['__MONOTONIC_TIMESTAMP']) * 1000 < first_role,
                    'stock affinity rejection is not from this scheduler at startup')
            failed_control.append(message)
    log = record['startup_log']
    if log is not None:
        prior=record['before']
        logpath=Path(log['path'])
        require(prior['boot']==w.BOOT and prior['parent']==str(w.ROOT/'evidence') and
                logpath.parent==w.ROOT/'evidence' and re.fullmatch(r'scheduler-[0-9]+[.]log',logpath.name) and
                isinstance(prior['names'],list) and all(isinstance(n,str) for n in prior['names']) and
                logpath.name not in prior['names'] and 0 < prior['host_ns'] < started,
                'stock scheduler log was not newly created for this launch')
        require(log['path'] == state['log'] and log['path'].startswith(str(w.ROOT)+'/') and
                log['pid'] == int(pid) and log['ticks'] == status['scheduler']['start_ticks'] and
                log['boot'] == w.BOOT and log['exe'] == spec['argv'][0] and log['fd'] in (1, 2) and
                w.positive_int(log['inode']) and w.positive_int(log['device']) and
                0 < started <= log['host_ns'] < first_role, 'unbound stock startup descriptor')
        data = base64.b64decode(log['data_b64'], validate=True)
        require(len(data) <= 262144, 'oversized stock startup log')
        failed_control.extend(message for message in data.decode(errors='replace').splitlines()
                              if is_control_rejection(message))
    require(failed_control, 'no scheduler-bound stock control-affinity rejection')
    return failed_control


def timing_proof(arm, status, prior_server, prior_client):
    intervals = status['server_intervals']
    client = status['cache']['acquisition_clock']
    require(intervals.keys() == set(arm['roles']) and client.keys() == {'co', 'alone'} and
            prior_server < status['scheduler_server_start_ns'] <
            min(bounds[0] for bounds in intervals.values()),
            'absolute scheduler startup or case clock scope contradicts paired arm order')
    prior_server = status['scheduler_server_start_ns']
    for role in arm['roles']:
        group = client.get(role)
        start, end = group['server_outer_ns'] if group is not None else intervals[role]
        require(type(start) is int and type(end) is int and prior_server < start < end,
                'absolute server clock contradicts paired arm order')
        prior_server = end
        if group is not None:
            first, last = intervals[role]
            require(start <= first < last <= end and prior_client < group['origin_ns'] < group['end_ns'],
                    'absolute client or mapped cache clock contradicts paired arm order')
            prior_client = group['end_ns']
    return prior_server, prior_client


def report_metrics(status):
    cache = status.get('cache')
    if not cache:
        return
    for arm in cache['arms'].values():
        full = arm['full']
        pct = full['min_achieved_pct']
        full['achieved_rps'] = full['per_service_rps'] * pct / 100 if pct is not None else None
        for window in arm['pacing'].values():
            for scope in ('full', 'overlap'):
                for field in ('write', 'release'):
                    key = f'{scope}_{field}'
                    window[key+'_count'] = round(window[key] * window[scope+'_n'])


def measured(status):
    if not status['chronology'] or 'cache' not in status:
        return {}
    full = status['cache']['arms']['co']['full']
    return dict(cache_rps=full['achieved_rps'], first_p99_us=full['first_p99_us'],
                all_p99_us=full['all_p99_us'], guest_mib_s=status['guest']['co_mib_s'],
                host_mib_s=status['host']['co_mib_s'],
                guest_dedicated_mib_s=status['guest']['dedicated_mib_s'],
                host_dedicated_mib_s=status['host']['dedicated_mib_s'])


def summary(results):
    pairs = {n: {} for n in range(1, len(SEEDS)+1)}
    by_mode = {mode: [] for mode in MODES}
    for status in results:
        values = measured(status)
        pairs[status['block']][status['mode']] = values
        if values:
            by_mode[status['mode']].append(values)
    deltas = []
    for block, pair in pairs.items():
        stock, patch = (pair.get(mode, {}) for mode in MODES)
        deltas.append(dict(block=block, patch_minus_stockmask={
            metric: patch[metric] - stock[metric] for metric in patch.keys() & stock.keys()
            if patch[metric] is not None and stock[metric] is not None}))
    variation = {}
    for mode, rows in by_mode.items():
        variation[mode] = {}
        for metric in (rows[0] if rows else ()):
            values = [row[metric] for row in rows if row[metric] is not None]
            if values:
                variation[mode][metric] = dict(n=len(values), minimum=min(values),
                                               median=statistics.median(values), maximum=max(values))
    return deltas, variation


def replay_arms(evidence, run_dir, plan, mode_plans, runtime):
    w = evidence.witness
    raw = evidence.raw
    plan_hash = digest(run_dir/'plan.json')
    local_cursor = plan['sealed_ns']
    server_cursor = client_cursor = 0
    invocations, schedulers = set(), set()
    siblings = None
    results = []
    for arm in plan['acquisition_order']:
        block, mode = arm['block'], arm['mode']
        directory = run_dir/mode/f'b{block}'
        status = dict(block=block, mode=mode, seed=arm['seed'], passed=False, chronology=False)
        try:
            start = read_attempt(w, directory, arm, plan_hash, local_cursor)
            local_cursor = start
            outcome = (read_outcome(w, directory, start) if (directory/'outcome.json').exists()
                       else recovered_closure(evidence,directory,arm,start))
            local_cursor = outcome['end_ns']
            status['acquisition'] = outcome['status']
            if outcome['status'] != 'acquired':
                status['error'] = outcome['error']
            else:
                observed, end = w.replay_block(raw, directory, mode_plans[mode], block, start, runtime)
                status.update(observed)
                if 'error' not in observed:
                    report_metrics(status)
                    require(start < end < local_cursor, 'role timeline outside the absolute arm')
                    invocation = status['scheduler_invocation']
                    scheduler = (status['scheduler']['pid'], status['scheduler']['start_ticks'])
                    require(invocation not in invocations and scheduler not in schedulers,
                            'scheduler instance reused between absolute arms')
                    require(siblings is None or siblings == status['siblings'],
                            'physical sibling topology changed between absolute arms')
                    sv, cl = timing_proof(arm, status, server_cursor, client_cursor)
                    server_cursor, client_cursor = sv, cl
                    invocations.add(invocation)
                    schedulers.add(scheduler)
                    siblings = status['siblings']
                    status['chronology'] = True
                    if mode == 'stockmask':
                        mode_plan = mode_plans[mode]
                        try:
                            status['rejected_control_affinity'] = affinity_rejection(
                                w, directory, status, mode_plan['scheduler'])
                        except ERRORS:
                            status['failed_gates'].append('stock control affinity rejection')
                            raise
        except ERRORS as exc:
            status.update(passed=False, error=f'{type(exc).__name__}: {exc}')
        results.append(status)
    return results


def conclusion(plan, plan_hash, results):
    complete = ([(r['block'], r['mode']) for r in results] == order() and
                all(r['chronology'] for r in results))
    qualifies = {mode: complete and all(r['passed'] for r in results if r['mode'] == mode)
                 for mode in MODES}
    deltas, variation = summary(results)
    reference = peak_reference(plan['plan_authority'])
    return dict(study=plan['study'], passed=any(qualifies.values()), complete_chronology=complete,
                qualifying_modes=qualifies, relative_decision={mode: False for mode in MODES},
                plan_sha256=plan_hash, calibration_decision_sha256=CAL_SHA,
                historical_stock_co=plan['plan_authority']['stock_co'],
                historical_peak_mib_s=float(reference), absolute_guest_floor_mib_s=float(Fraction(95, 100)*reference),
                blocks=results, paired_differences=deltas, variation=variation,
                cpu_accounting=dict(physical_service_cores=2, service_cpus=[3, 4], bootstrap=[3],
                                    declared_cpus={'stockmask': [2, 3, 4], 'twocore': [3, 4]},
                                    host_cpu=2, host_policy='SCHED_OTHER', client_cpu=8,
                                    shared_housekeeping='CPU 0 supervision and machine-wide housekeeping/ksched are accounted separately.'),
                work_rate='verified bytes per launch-through-exit server monotonic second',
                interpretation='Absolute service feasibility against the fixed historical guest floor. '
                               'The independent host CPU still shares machine housekeeping.')


def replay(evidence, run_dir, plan_sha=None):
    plan, modes, runtime = load_plan(evidence, run_dir, plan_sha)
    results = replay_arms(evidence, run_dir, plan, modes, runtime)
    return conclusion(plan, digest(run_dir/'plan.json'), results)


def resume_cursor(evidence, run_dir, plan):
    """Recover only unstarted suffix work after conservative idle verification."""
    w = evidence.witness
    cursor = plan['sealed_ns']
    plan_hash = digest(run_dir/'plan.json')
    pending = []
    for arm in plan['acquisition_order']:
        directory = run_dir/arm['mode']/f"b{arm['block']}"
        if not directory.exists():
            pending.append(arm)
            continue
        require(not pending, 'existing arm follows an unstarted arm in prospective order')
        start = read_attempt(w, directory, arm, plan_hash, cursor)
        if not (directory/'outcome.json').exists():
            if (directory/'closure.json').is_file():
                outcome=recovered_closure(evidence,directory,arm,start)
            else:
                now = time.time_ns()
                require(start < now < w.LAUNCH_NS, 'interrupted arm recovery is outside the launch interval')
                outcome=dict(status='interrupted',end_ns=now,attempt_sha256=digest(directory/'attempt.json'),
                             error='Controller interrupted. Idle and restored Linux verified on resume.')
            publish_json(directory/'outcome.json',outcome)
        cursor = read_outcome(w, directory, start)['end_ns']
    return pending, cursor


def acquire(evidence, run_dir, overlays, *, resume=False, plan_sha=None):
    import fcntl

    w = evidence.witness
    raw = evidence.raw
    remote = evidence.load('remote_trial')
    configs = evidence.load('configs')
    with (raw/'absolute-release.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not resume:
            plan_sha = seal_plan(evidence, run_dir, overlays)
        plan, mode_plans, _ = load_plan(evidence, run_dir, plan_sha)
        remote.check_live()
        configs.idle()
        evidence.load('stack_period').guard_phase('linux')
        pending, cursor = resume_cursor(evidence, run_dir, plan)
        for mode, mode_plan in mode_plans.items():
            script = run_dir/mode/mode_plan['native_script']
            target = remote.svcroot+'/'+script.name
            remote.put(remote.server, script, target)
            require(remote.get(remote.server, ['sha256sum', target]).split()[0] == mode_plan['native_sha256'],
                    'deployed absolute native derivative changed')

        plan_hash = digest(run_dir/'plan.json')
        print(f'Absolute plan SHA-256 {plan_hash}', file=sys.stderr, flush=True)
        for arm in pending:
            remote.check_live()
            block, mode = arm['block'], arm['mode']
            evidence.fresh(raw, arm['cases'])
            start = time.time_ns()
            require(cursor < start < w.LAUNCH_NS, 'absolute acquisition launch cutoff')
            mode_dir = run_dir/mode
            directory = mode_dir/f'b{block}'
            directory.mkdir(mode=0o700)
            publish_json(directory/'attempt.json', attempt_scope(arm, plan_hash, start))
            outcome = dict(attempt_sha256=digest(directory/'attempt.json'))
            try:
                w.run_block(raw, configs.OUT, mode_dir, mode_plans[mode], block)
                outcome.update(status='acquired', closure_sha256=digest(directory/'closure.json'))
            except ERRORS as exc:
                outcome.update(status='failed', error=f'{type(exc).__name__}: {exc}')
            cursor = time.time_ns()
            publish_json(directory/'outcome.json', dict(outcome, end_ns=cursor))
            print(arm['cases']['epoch'], outcome['status'], file=sys.stderr, flush=True)
            # A transport or cleanup failure can leave processes active.
            if outcome['status'] != 'acquired':
                break
    return replay(evidence, run_dir, plan_sha)


def json_safe(value):
    if isinstance(value, float) and not (-float('inf') < value < float('inf')):
        return None
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [json_safe(item) for item in value]
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('run', 'resume', 'replay'))
    parser.add_argument('--raw', type=Path, default=DEFAULT_RAW,
                        help='archived or original burst raw directory')
    parser.add_argument('--run-dir', type=Path, help='absolute evidence directory within --raw')
    parser.add_argument('--stock-overlay')
    parser.add_argument('--patch-overlay')
    parser.add_argument('--plan-sha256', help='externally recorded SHA-256 of the campaign plan')
    args = parser.parse_args()
    if args.action == 'run' and (not args.stock_overlay or not args.patch_overlay):
        parser.error('run requires --stock-overlay and --patch-overlay')
    if args.action != 'run' and (args.stock_overlay or args.patch_overlay):
        parser.error('resume and replay read overlays from the sealed plan')
    if args.action == 'run' and args.plan_sha256:
        parser.error('the plan SHA-256 is available after sealing')
    if args.action != 'run' and not re.fullmatch(r'[0-9a-f]{64}', args.plan_sha256 or ''):
        parser.error('resume and replay require the externally recorded --plan-sha256')
    raw = args.raw.resolve()
    run_dir = (args.run_dir or raw/'junction-focus/two-core/absolute-release').resolve()
    if not run_dir.is_relative_to(raw) or run_dir == raw:
        parser.error('--run-dir must be below --raw')
    try:
        evidence = Evidence(raw, live=args.action != 'replay')
        if args.action == 'replay':
            result = replay(evidence, run_dir, args.plan_sha256)
        else:
            result = acquire(evidence, run_dir,
                             dict(stockmask=args.stock_overlay, twocore=args.patch_overlay),
                             resume=args.action == 'resume', plan_sha=args.plan_sha256)
    except ERRORS as exc:
        result = dict(study='absolute-release', passed=False, error=f'{type(exc).__name__}: {exc}')
    print(json.dumps(json_safe(result), indent=2, allow_nan=False))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())

#!/usr/bin/env python3
"""Collect the frozen Junction bootstrap-placement experiment.

Use "order pilot jf-chp-aff1" or "order held jf-cha-aff1" for the exact rows.
On the reserved pair, run "stage jf-chp-aff1 jf-cha-aff1". Keep its printed
pilot and held plan hashes. Run "pilot jf-cha-aff1 --plan-sha256 PILOT_SHA".
After independent operational replay, publish pilot-replay.json and
pilot-admission.json in the stage directory. Then run
"held jf-cha-aff1 --plan-sha256 HELD_SHA". See ADMISSION_HELP below.

Stage and acquisition are create-once. A failed preflight that created no run
can be retried with the same exact plan hash after resolving its cause. If
stage or pilot started and failed, preserve the directory, establish pair
custody, and use a fresh paired stamp suffix only under the lead's direction.
Once held starts, preserve any partial run and report the unacquired cells.
The existing hard launch and stop deadlines apply to every role.
"""
import argparse
import datetime
import hashlib
import inspect
from itertools import groupby
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import time
from types import SimpleNamespace


sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
STUDY = 'bootstrap-alternative'
ADMISSION_METHOD = 'bootstrap-alternative-operational-v1'
ACTOR_NAME = 'bootstrap_actor.py'
STAMPS = {'pilot': 'jf-chp-aff1', 'held': 'jf-cha-aff1'}
SEEDS = {'pilot': (80711,), 'held': tuple(range(80721, 80726))}
ARMS = {'stock4': ('hw50', 4), 'stock2': ('hw50', 2), 'shared4': ('shared', 4)}
ARM_ORDER = (
    ('stock4', 'stock2', 'shared4'),
    ('stock2', 'shared4', 'stock4'),
    ('shared4', 'stock4', 'stock2'),
    ('stock2', 'shared4'),
    ('shared4', 'stock2'),
)
BOOTS = ('55c9e9ad-ad82-4822-b0e4-807c6e312591', '02ba7db3-2e78-4005-91de-e9711f73217c')
LAUNCH = int(datetime.datetime.fromisoformat('2026-12-03T07:15:00-05:00').timestamp())
STOP = LAUNCH + 900
PINS = {
    'tenant_actor.py': '72e545b061a9a0e157473370a550aef3ff6f005e8b322e0276b4a609c45df913',
    'tenant_study.py': '9d7b1cc0010532daf233858a265a0e842bc675cd55c9709a711755639ee2e9d8',
    'tenant_replay.py': '95789c24a6e1f8e4f22442f89f428ce91a33018c7ae5ce05024ff456388b7654',
    'bootstrap-alternative.md': '4f1c0d18ef435bd84dbf22a58c7c76abd2dc5783bb493958680af75b7c2643bb',
}

ADMISSION_HELP = """Independent replay handoff
Use the parent replay's raw evidence/custody checks with a separate adapter.
In read_stage/plans use junction-focus/bootstrap-alternative, the two fresh
stamps, seeds/order and method from the sealed plans, the captured
bootstrap_actor.py, the exact derived source pins, and both plan/seal hashes.
Extend held_admission to bind the same report, token and stage seal as below
and check the token timestamp precedes the held manifest's started_ns.
In check_drain and actor_role use followup/bootstrap-alternative for the
actor output and predecessor paths. Keep the junction-churn unit names (they
share the parent inventory guard), CPU 0 supervisor/argv, and all scheduler,
worker, archive, clock and ELF checks. For stock2 only require 2 in the unit's
effective CPU set, per-case taskset -c 2, bootstrap_cpu=2, the four early CPU 02
markers in the original log followed by the CPU 04 control marker and version,
and every saved runtime sample (stable child/cgroup, singleton CPU 2 or 4, no
return after a sampled transition). Reconcile first/last with the sample list.
Keep stock application eligibility at {4} for the scheduler, cache and
compressor. Keep the stock control helper on 2 and the poller on 3.
Preserve the parent's runtime/log rules in both other arms. Check sentinel
against the same case, slot and worker, after the GET window. Preserve paired
alone controls, row-specific failures and the SLO gates for held analysis.
Replace report_effect's quiet/pulse-by-mode grouping with row.arm and block.
Use only the single same-block dedicated denominator. The five practical
effects are (shared4 pulse rate - stock2 pulse rate) / dedicated rate.
Preserve 0.10 mean gain, paired 95% lower endpoint above zero, and full and
protected gates for all practical pairs. Report the three same-seed stock4
versus stock2 placement contrasts separately.

Save the adapted pilot replay as pilot-replay.json with the parent replay
fields plus study=bootstrap-alternative and method=bootstrap-alternative-
operational-v1 (a single string), seal_sha256 and held_plan_sha256. Include
all seven ordered cells and their operational gates, operational_gates_passed,
passed, source reducer hash, deployment/plan/manifest hashes and empty
integrity_errors. The collector checks these against the closed pilot and
rechecks the original role archives. Pilot SLO fields do not select admission.

The lead publishes pilot-admission.json with schema=1, study and method as
above, passed=true, admitted_ns (Unix ns after the closed pilot and before
held), pilot_plan_sha256, pilot_manifest_sha256, held_plan_sha256, seal_sha256,
and pilot_replay_sha256. SHA-256 values cover exact stored bytes. Preserve both
files under lead custody, along with the printed prospective hashes.
"""


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def pinned_source(name):
    data = (HERE / name).read_bytes()
    require(sha(data) == PINS[name], f'fixed source changed: {name}')
    return data


def source_namespace(source, path):
    namespace = dict(__file__=str(path), __name__=path.stem)
    exec(compile(source, str(path), 'exec'), namespace)
    return namespace


def parent_driver():
    path = HERE / 'tenant_study.py'
    return SimpleNamespace(**source_namespace(pinned_source(path.name), path))


PARENT = parent_driver()
REPLAY = SimpleNamespace(**source_namespace(pinned_source('tenant_replay.py'), HERE / 'tenant_replay.py'))


def stock2_log(captured):
    """Prove placement from the original log with a CPU-tagged runtime prefix."""
    data = bytes(captured)
    require(data.endswith(b'\n'), 'incomplete stock2 log')
    lines = data.split(b'\n')[:-1]
    answers = [line for line in lines if line.lstrip().lower().startswith(b'memcached ')]
    require(answers == [b'memcached 1.6.24'], 'expected exactly one complete memcached 1.6.24 version line')
    patterns = {
        'provisioned': rb'cfg: provisioned 1 cores \(0 guaranteed, 1 burstable, 0 spinning\)',
        'priority': rb'cfg: task is best effort \(BE\)',
        'address': rb'addr:\s+10\.10\.1\.4',
        'spawning': rb'\bspawning 1 kthreads?',
        'control': rb'started control server on port 47',
    }
    positions, registration = {}, {}
    prefix = rb'\[\s*\d+\.\d+\] CPU (\d{2})\| <5> '
    for key, pattern in patterns.items():
        matches = [(index, line) for index, line in enumerate(lines)
                   if re.search(pattern + rb'[ \t]*$', line)]
        require(len(matches) == 1, f'missing or ambiguous stock2 marker: {key}')
        index, line = matches[0]
        label = rb'(?:[a-z_]+: )?' if key == 'spawning' else b''
        tagged = re.fullmatch(prefix + rb'[ \t]*' + label + pattern + rb'[ \t]*', line)
        require(tagged is not None and tagged[1] == (b'04' if key == 'control' else b'02'),
                f'wrong stock2 marker CPU: {key}')
        positions[key] = index
        registration[key] = line.decode('ascii', errors='replace')
    control = positions.pop('control')
    require(max(positions.values()) < control < lines.index(answers[0]),
            'expected early stock2 markers, CPU 04 registration, then version')
    return registration


def stock2_sample(info, previous):
    """Each CPU and affinity stream can advance from 2 to 4 only once."""
    require(type(info['cpu']) is int and info['cpu'] in (2, 4)
            and info['cpus'] in ([2], [4])
            and type(info['cpus'][0]) is int, 'stock2 runtime left counted singleton CPUs')
    if previous is not None:
        require(previous['cpu'] <= info['cpu'] and previous['cpus'][0] <= info['cpus'][0],
                'stock2 runtime returned to CPU 2 after handoff')
    # Affinity and last-executed CPU are sequential reads across a possible IAS handoff.


def replace_anchor(source, old, new):
    require(source.count(old) == 1, f'actor source anchor drift: {old!r}')
    return source.replace(old, new)


def actor_source():
    """Generate a standalone actor from the fixed parent, one counted edit at a time."""
    source = pinned_source('tenant_actor.py').decode('utf-8')
    selector = (r'jf-ch(?P<stage>[pa])-aff1(?:-[a-z0-9]+)*-b(?P<block>[1-5])-'
                r'(?P<arm>stock4|stock2|shared4)-pulse')
    edits = (
        ("CASE = re.compile(r'jf-ch[ap][a-z0-9-]{0,64}')",
         f'CASE = re.compile({selector!r})\nARMS = {ARMS!r}'),
        ("    args.pid, args.ticks = int(args.pid), int(args.ticks)",
         """    selected = CASE.fullmatch(args.case)
    arm = selected['arm']
    block = int(selected['block'])
    stage = selected['stage']
    if (len(args.case.rsplit('-b', 1)[0]) > 38
            or args.action not in ('pulse', 'sentinel') or args.mode != ARMS[arm][0]
            or (stage == 'p' and block != 1) or (block > 3 and arm == 'stock4')):
        parser.error('invalid bootstrap arm, stage, role or mode')
    args.bootstrap_cpu = ARMS[arm][1]
    args.pid, args.ticks = int(args.pid), int(args.ticks)"""),
        ("ROOT/followup/churn/CASE/ACTION", "ROOT/followup/bootstrap-alternative/CASE/ACTION"),
        ("allow CPU 4 and, for shared IAS, CPU 2.",
         "allow CPU 4 and, for stock2 or shared IAS, CPU 2."),
        ("churn = owned('churn', directory(base))", "churn = owned('bootstrap-alternative', directory(base))"),
        ("folder = base / 'churn' / args.case / args.action",
         "folder = base / 'bootstrap-alternative' / args.case / args.action"),
        ("required = {0, 4, 2} if args.mode == 'shared' else {0, 4}",
         "required = {0, 4, 2} if args.mode == 'shared' or args.bootstrap_cpu == 2 else {0, 4}"),
        ("def observe_runtime(child, slot, unit, scheduler_info, executable):",
         inspect.getsource(stock2_sample) + '\n\n' +
         "def observe_runtime(child, slot, unit, scheduler_info, executable, bootstrap_cpu):"),
        ("""        require(after['cpu'] in eligible and len(cpus) == 1 and cpus <= set(eligible),
                'live tenant placement outside its application CPUs')
        info = dict(after, cpus=sorted(cpus), observed_host_ns=time.monotonic_ns())""",
         """        info = dict(after, cpus=sorted(cpus), observed_host_ns=time.monotonic_ns())
        if bootstrap_cpu == 2:
            samples = record.setdefault('runtime_samples', [])
            samples.append(info)  # Retain the observation even when it fails a placement gate.
            stock2_sample(info, samples[-2] if len(samples) > 1 else None)
        else:
            require(after['cpu'] in eligible and len(cpus) == 1 and cpus <= set(eligible),
                    'live tenant placement outside its application CPUs')"""),
        ("def evaluate_log(captured, slot, scheduler_info):",
         inspect.getsource(stock2_log) + '\n\n' +
         """def evaluate_log(captured, slot, scheduler_info, bootstrap_cpu):
    if bootstrap_cpu == 2:
        require(scheduler_info['app_cpus'] == [4], 'stock2 requires the unmodified stock guest pool')
        slot['registration'] = stock2_log(captured)
        slot['child']['bootstrap_cpu'] = 2
        slot['version_line'] = VERSION.decode('ascii')
        return"""),
        ("                                receipt['software']['files']['runtime'])",
         "                                receipt['software']['files']['runtime'], int(receipt['argv'][2]))"),
        ("    evaluate_log(captured, slot, receipt['scheduler'])",
         "    evaluate_log(captured, slot, receipt['scheduler'], int(receipt['argv'][2]))"),
        ("receipt['argv'] = ['taskset', '-c', '4', *runtime_args(",
         "receipt['argv'] = ['taskset', '-c', str(args.bootstrap_cpu), *runtime_args("),
    )
    for old, new in edits:
        source = replace_anchor(source, old, new)
    compile(source, ACTOR_NAME, 'exec')
    return source.encode('utf-8')


def stamp(value, stage):
    require(type(value) is str and len(value) <= 38
            and re.fullmatch(STAMPS[stage] + r'(?:-[a-z0-9]+)*', value),
            f'invalid {stage} bootstrap stamp')
    return value


def order(stage, name):
    stamp(name, stage)
    rows = []
    for block, seed in enumerate(SEEDS[stage], 1):
        prefix = f'{name}-b{block}'
        den = prefix + '-ded'
        dedicated = dict(case=den, block=block, seed=seed, mode='hw50', arm=None,
                         role='dedicated', epoch=None, alone=None, ded=den)
        if block % 2:
            rows.append(dedicated)
        for arm in ARM_ORDER[block - 1]:
            mode, _ = ARMS[arm]
            epoch = f'{prefix}-{arm}'
            alone = f'{epoch}-alone'
            for role in (('alone', 'pulse') if block % 2 else ('pulse', 'alone')):
                rows.append(dict(case=f'{epoch}-{role}', block=block, seed=seed, mode=mode,
                                 arm=arm, role=role, epoch=epoch, alone=alone, ded=den))
        if not block % 2:
            rows.append(dedicated)
    return rows


def plan_for(stage, deployment, deployment_sha, schedules):
    method = {key: value for key, value in PARENT.METHOD.items() if key != 'transient_cpu'}
    method['bootstrap_cpu_by_arm'] = {arm: cpu for arm, (_, cpu) in ARMS.items()}
    name = deployment['stamps'][stage]
    return dict(schema=1, study=STUDY, stage=stage, stamp=name, created_ns=deployment['created_ns'],
                deployment_sha256=deployment_sha, method=method, schedules=schedules, rows=order(stage, name))


def source_pins():
    for name in PINS:
        pinned_source(name)
    files = (*PARENT.SOURCE_FILES, 'burst/summary_tables.py',
             *(f'junction/{name}' for name in PINS), 'junction/bootstrap_study.py')
    return {name: PARENT.digest(PARENT.FOLLOWUP / name) for name in dict.fromkeys(files)}


def directory_for(deps, held_stamp):
    return deps.C.OUT / STUDY / stamp(held_stamp, 'held')


def actor_path(deps, held_stamp, actor_sha):
    return f'{deps.R.svcroot}/{STUDY}-actors/{held_stamp}/bootstrap_actor-{actor_sha}.py'


def check_host_claims(deps, hardware=None):
    remote = deps.R
    require(tuple(remote.BOOTS) == BOOTS and (remote.server['boot'], remote.client['boot']) == BOOTS
            and remote.server['root'] == REPLAY.REMOTE and remote.svcroot == REPLAY.SRV
            and (remote.LAUNCH_AT, remote.STOP_AT) == (LAUNCH, STOP), 'wrong pair claims or cutoffs')
    if hardware is not None:
        require((hardware['server']['boot'], hardware['client']['boot']) == BOOTS,
                'stage hardware boot differs from the pinned pair')


def verify_sources(folder, deployment):
    source = actor_source()
    actor = deployment['actor']
    require(actor['local'] == ACTOR_NAME and (folder / ACTOR_NAME).resolve() == folder / ACTOR_NAME
            and (folder / ACTOR_NAME).read_bytes() == source and actor['sha256'] == sha(source),
            'staged actor differs from the derived source')
    require(deployment['sources'] == source_pins(), 'collector source changed')


def verify_stage(deps, folder, deployment):
    check_host_claims(deps, deployment['hardware'])
    verify_sources(folder, deployment)
    require(PARENT.local_pins(deps) == deployment['local_pins'], 'local deployment changed')
    actor = deployment['actor']
    require(actor['path'] == actor_path(deps, folder.name, actor['sha256']), 'wrong deployed actor path')
    io, server_pins, client_pins = PARENT.pins_for(deps)
    require(io == deployment['scheduler'] and
            PARENT.hardware(deps, {**server_pins, actor['path']: actor['sha256']}, client_pins)
            == deployment['hardware'], 'deployment or empirical hardware changed')


def dependencies():
    deps = PARENT.dependencies()
    check_host_claims(deps)
    return deps


def collector():
    """Rebind only the hooks of a private instance of the pinned controller."""
    path = HERE / 'tenant_study.py'
    namespace = source_namespace(pinned_source(path.name), path)
    parent_actor_run = namespace['ActorRun']

    class BootstrapActorRun(parent_actor_run):
        def __init__(self, deps, cell, row, role, actor, scheduler):
            super().__init__(deps, cell, row, role, actor, scheduler)
            self.path = f"{self.remote.svcroot}/{STUDY}/{row['case']}/{role}"

    namespace.update(ActorRun=BootstrapActorRun, verify_sources=verify_sources, verify_stage=verify_stage)
    return SimpleNamespace(**namespace)


def schedules_for(deps):
    # Reuse the original generator and length/digest checks in a private namespace.
    driver = parent_driver()
    driver.schedules_for.__globals__['SEEDS'] = SEEDS
    schedules = driver.schedules_for(deps)
    require(len(set(schedules.values())) == 6, 'schedule digest reused across seeds')
    return schedules


def freeze(stage_plans, deployment_sha, sealed_ns):
    return dict(schema=1, study=STUDY, deployment_sha256=deployment_sha, sealed_ns=sealed_ns,
                **{name + '_plan_sha256': value[1] for name, value in stage_plans.items()})


def stage(deps, pilot_stamp, held_stamp):
    stamp(pilot_stamp, 'pilot')
    folder = directory_for(deps, held_stamp)
    check_host_claims(deps)
    remote = deps.R
    source = actor_source()
    actor_sha = sha(source)
    sources = source_pins()
    io, server_pins, client_pins = PARENT.pins_for(deps)
    receipts = PARENT.local_pins(deps)
    schedules = schedules_for(deps)
    remote.check_live()
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    (folder.parent / 'pilot-stamps' / pilot_stamp).mkdir(parents=True, exist_ok=False)
    PARENT.assert_idle(deps, folder / 'stage-inventory-before.json')
    captured = folder / ACTOR_NAME
    with captured.open('xb') as output:
        output.write(source)
    staged = actor_path(deps, held_stamp, actor_sha)
    parent = Path(staged).parent
    remote.get(remote.server, ['mkdir', '-p', str(parent.parent)])
    remote.get(remote.server, ['mkdir', '--', str(parent)])
    remote.put(remote.server, captured, staged)
    hardware = PARENT.hardware(deps, {**server_pins, staged: actor_sha}, client_pins)
    check_host_claims(deps, hardware)
    PARENT.assert_idle(deps, folder / 'stage-inventory-after.json')
    deployment = dict(schema=1, study=STUDY, created_ns=time.time_ns(), sources=sources,
                      stamps=dict(pilot=pilot_stamp, held=held_stamp), scheduler=io,
                      local_pins=receipts, hardware=hardware, launch_cutoff=LAUNCH, stop_cutoff=STOP,
                      actor=dict(path=staged, sha256=actor_sha, local=ACTOR_NAME))
    deployment_path = folder / 'deployment.json'
    PARENT.save(deployment_path, deployment)
    deployment_sha = PARENT.digest(deployment_path)
    plans = {}
    for name in SEEDS:
        path = folder / f'{name}-plan.json'
        plan = plan_for(name, deployment, deployment_sha, schedules)
        PARENT.save(path, plan)
        plans[name] = plan, PARENT.digest(path)
    seal = freeze(plans, deployment_sha, time.time_ns())
    PARENT.save(folder / 'stage-seal.json', seal)
    return dict(action='stage', directory=str(folder), **seal,
                seal_sha256=PARENT.digest(folder / 'stage-seal.json'))


def read_bound(path):
    require(path.resolve() == path and path.is_file(), f'invalid receipt path: {path}')
    data = path.read_bytes()
    return REPLAY.decode(data), sha(data)


def load_frozen(deps, folder):
    deployment, deployment_sha = read_bound(folder / 'deployment.json')
    require(type(deployment['schema']) is int and deployment['schema'] == 1
            and deployment['study'] == STUDY and deployment['stamps']['held'] == folder.name
            and (deployment['launch_cutoff'], deployment['stop_cutoff']) == (LAUNCH, STOP),
            'wrong stage deployment')
    check_host_claims(deps, deployment['hardware'])
    verify_sources(folder, deployment)
    require(deployment['actor']['path'] == actor_path(deps, folder.name, deployment['actor']['sha256']),
            'wrong deployed actor path')
    schedules = schedules_for(deps)
    plans = {}
    for name in SEEDS:
        plan, pin = read_bound(folder / f'{name}-plan.json')
        expected = plan_for(name, deployment, deployment_sha, schedules)
        require(json.dumps(plan, sort_keys=True) == json.dumps(expected, sort_keys=True),
                f'{name} plan differs from the frozen design')
        plans[name] = plan, pin
    seal, seal_sha = read_bound(folder / 'stage-seal.json')
    sealed_ns = REPLAY.ns(seal['sealed_ns'])
    require(REPLAY.ns(deployment['created_ns']) <= sealed_ns <= time.time_ns()
            and json.dumps(seal, sort_keys=True) == json.dumps(freeze(plans, deployment_sha, sealed_ns), sort_keys=True),
            'stage seal does not bind both prospective plans')
    return deployment, plans, seal, seal_sha


def verify_stock2_slot(slot, index, role, anchor, receipt, files, limits):
    number = REPLAY.ns(slot['number'])
    intended = REPLAY.ns(slot['intended_host_ns'])
    deadline = REPLAY.ns(slot['deadline_host_ns'])
    finished = REPLAY.ns(slot['finished_host_ns'])
    require(number == index and intended == anchor + (0 if role == 'sentinel' else index * REPLAY.PULSE_NS)
            and deadline == intended + REPLAY.LIMIT_NS and limits[0] < intended <= finished < limits[1]
            and (role == 'sentinel' or deadline < limits[1])
            and REPLAY.in_order(intended, slot['dispatch_host_ns'], slot['start_host_ns'],
                                slot['popen_return_host_ns'], slot['exit_host_ns'],
                                slot['cleanup_finished_host_ns'], finished, deadline)
            and slot['ok'] is True and slot['timed_out'] is False and slot['error'] is None
            and type(slot['returncode']) is int and slot['returncode'] == 0,
            'stock2 slot chronology or exit differs')
    child = slot['child']
    first = child['at_spawn']
    cgroup = receipt['unit']['cgroup']
    require(child['pid'] == first['pid'] == first['session'] == first['pgrp'] and first['pid'] > 1
            and first['start_ticks'] > 0 and first['ppid'] == receipt['supervisor']['pid']
            and REPLAY.identity(first) == REPLAY.identity(child['before_cleanup'])
            and child['unit_clean'] is True and child['other_unit_pids'] == []
            and child['exit_observation'] == 'waitid' and child['bootstrap_cpu'] == 2,
            'stock2 child identity or cleanup differs')
    samples = child['runtime_samples']
    require(type(samples) is list and samples and samples[0] == child['first_runtime']
            and samples[-1] == child['last_runtime'], 'stock2 lacks complete live runtime evidence')
    previous = None
    observed = slot['popen_return_host_ns']
    for info in samples:
        stock2_sample(info, previous)
        host_ns = REPLAY.ns(info['observed_host_ns'])
        require(observed <= host_ns <= slot['exit_host_ns'] and info['cgroup'] == cgroup
                and REPLAY.identity(info) == REPLAY.identity(first)
                and info['state'] not in ('Z', 'X', 'x'), 'stock2 live sample lost identity, cgroup or clock')
        previous, observed = info, host_ns
    name = f'slot-{index}.log'
    log = files[name]
    require(slot['log'] == dict(path=name, bytes=len(log), sha256=sha(log), complete=True)
            and slot['registration'] == stock2_log(log) and slot['version_line'] == REPLAY.VERSION.decode(),
            'stock2 raw log differs from receipt')


def verify_pulse_pair(deps, cell, row, deployment, captured):
    scheduler = REPLAY.read(cell / 'scheduler.json')
    hw = deployment['hardware']['server']['pins']
    mode, cpu = ARMS[row['arm']]
    eligible = REPLAY.CPU[mode]
    require(row['mode'] == mode, 'pilot arm and scheduler disagree')
    guest_archive = deps.R.raw / 'ias/guests' / row['case'] / 'evidence.tar.gz'
    worker_files = REPLAY.archive(guest_archive)
    worker = REPLAY.decode(worker_files['receipt.json'])
    first_line = worker_files['samples.jsonl'].split(b'\n', 1)[0] + b'\n'
    first_sample = REPLAY.decode(first_line)
    worker_folder = f'{deps.R.svcroot}/ias/{row["case"]}'
    previous = None
    children = set()
    for role, count in (('pulse', 6), ('sentinel', 1)):
        folder = cell / role
        before, after = (REPLAY.read(folder / (step + '.json')) for step in ('before', 'after'))
        require(REPLAY.in_order(before['wall_ns'], after['wall_ns'])
                and before['wall_ns'] < LAUNCH * REPLAY.PULSE_NS and after['wall_ns'] < STOP * REPLAY.PULSE_NS,
                'pilot actor crossed an authorized cutoff')
        files = REPLAY.archive(folder / 'evidence.tar.gz', ceiling=8 * 1024 * 1024)
        require(set(files) == {'actor.json', 'runtime.config', *(f'slot-{n}.log' for n in range(1, count + 1))},
                'pilot role archive differs from the planned members')
        raw = files['actor.json']
        receipt = REPLAY.decode(raw)
        unit, argv = PARENT.actor_command(deployment['actor']['path'], row, role, scheduler)
        remote = f'{deps.R.svcroot}/{STUDY}/{row["case"]}/{role}'
        command = REPLAY.read(folder / 'command.json')
        cg = '/system.slice/' + unit
        supervisor = receipt['supervisor']
        require(command['argv'] == argv and command['remote'] == remote
                and command['ssh_argv'][-len(argv):] == argv
                and receipt['schema_version'] == 1 and receipt['boot'] == scheduler['boot'] == BOOTS[0]
                and receipt['mode'] == mode and receipt['ok'] is True
                and receipt['error'] is None and receipt['signal'] is None
                and supervisor['cpu'] == 0 and supervisor['cpus'] == [0]
                and supervisor['policy'] == 'SCHED_OTHER' and supervisor['argv'] == argv[13:]
                and receipt['unit']['name'] == unit and receipt['unit']['cgroup'] == cg
                and {0, cpu, *eligible} <= set(receipt['unit']['cpus'])
                and REPLAY.in_order(before['host_ns'], receipt['armed_host_ns'],
                                    receipt['finished_host_ns'], after['host_ns']),
                'pilot actor command, CPU, boot, cgroup, or lifetime differs')
        sched = receipt['scheduler']
        require(sched['app_cpus'] == sorted(eligible) and sched['argv'] == scheduler['argv']
                and REPLAY.scheduler_id(sched) == REPLAY.scheduler_id(scheduler)
                and sched['executable']['sha256'] == scheduler['sha256'],
                'pilot actor scheduler or guest pool differs')
        config = remote + '/runtime.config'
        expected_argv = ['taskset', '-c', str(cpu), REPLAY.RUNTIME, config,
                         '--interpreter_path=' + REPLAY.REMOTE + '/baseline/install/bin/ld.so',
                         '--glibc_path=' + REPLAY.REMOTE + '/baseline/install/lib/',
                         '--ld_path=' + REPLAY.SRV + '/deps/usr/lib/x86_64-linux-gnu',
                         *[arg for arg in worker['argv'] if arg.startswith(('--uid=', '--gid='))],
                         '--port=47', '--', REPLAY.CACHE, '-V']
        require(receipt['argv'] == expected_argv and receipt['env'] == worker['env']
                and files['runtime.config'] == REPLAY.TEMPLATE and receipt['config']['path'] == config
                and receipt['config']['sha256'] == sha(files['runtime.config']),
                'pilot role runtime argv, environment or config differs')
        for name, binary in (('runtime', REPLAY.RUNTIME), ('memcached', REPLAY.CACHE),
                             ('scheduler', scheduler['argv'][0])):
            evidence = receipt['software']['files'][name]
            require(evidence['path'] == binary and evidence['sha256'] == hw[binary],
                    'pilot role used a different executable: ' + name)
        source = receipt['worker_input']
        require(source['folder'] == worker_folder and source['row'] == first_sample
                and source['sha256'] == sha(first_line) and source['line'] == first_line.decode(),
                'pilot actor worker anchor differs from the original sample')
        if role == 'pulse':
            limits = captured['overlap_host_ns']
            anchor = REPLAY.ns(first_sample['host_ns'])
            require(limits[0] == anchor and receipt['armed_host_ns'] <= anchor
                    and receipt['preceding_actor'] is None and receipt['worker_receipt'] is None
                    and captured['window_host_ns'][0] < limits[0] < limits[1] < captured['window_host_ns'][1],
                    'pilot pulse does not bind the worker and GET window')
        else:
            limits = (captured['window_host_ns'][1], after['host_ns'])
            anchor = REPLAY.ns(receipt['slots'][0]['intended_host_ns'])
            pred = receipt['preceding_actor']
            witness = receipt['worker_receipt']
            require(previous is not None and receipt['worker_input'] == previous['worker_input']
                    and previous['finished_host_ns'] <= worker['exit_host_ns'] < receipt['armed_host_ns'] <= anchor
                    and before['host_ns'] > max(limits[0], previous['drained_ns'])
                    and pred['path'] == remote.removesuffix('/sentinel') + '/pulse/actor.json'
                    and pred['sha256'] == previous['sha256'] and witness['path'] == worker_folder + '/receipt.json'
                    and witness['sha256'] == sha(worker_files['receipt.json']),
                    'pilot sentinel did not follow the same case, worker and completed window')
        finished = receipt['armed_host_ns']
        for index, slot in enumerate(receipt['slots'], 1):
            require(finished < slot['intended_host_ns'] <= slot['finished_host_ns'] <= receipt['finished_host_ns'],
                    'pilot slots are out of order')
            if cpu == 2:
                verify_stock2_slot(slot, index, role, anchor, receipt, files, limits)
            else:
                REPLAY.slot_event(slot, index, role, anchor, receipt, files, limits)
            child = slot['child']['at_spawn']
            children.add((child['pid'], child['start_ticks']))
            finished = slot['finished_host_ns']
        previous = dict(receipt, sha256=sha(raw), drained_ns=after['host_ns'])
    require(len(children) == 7, 'pilot pulse and sentinel must own seven fresh processes')


def verify_evidence_scope(deps, run, pilot, manifest):
    """Refuse references outside this pilot before hashing any off-stage file."""
    raw = deps.R.raw
    allowed = {str(run.relative_to(raw)) + '/'}
    mappings = set()
    records = []
    for row in pilot['rows']:
        name, epoch = row['case'], row['epoch']
        records.append(run / 'cells' / name / 'result.json')
        if epoch:
            allowed.update((f'capacity/{name}/', f'services/{epoch}/'))
        if row['role'] != 'alone':
            allowed.add(f'ias/guests/{name}/')
        if row['mode'] == 'shared':
            proof, _ = read_bound(run / 'epochs' / epoch / 'phase-proof.json')
            mapping = proof['mapping']
            require(re.fullmatch(r'shared-live-mapping-[0-9]+[.]json', mapping),
                    'invalid pilot placement map name')
            mappings.add(str((deps.C.OUT / mapping).relative_to(raw)))
        records.append(run / 'epochs' / (epoch or name) / 'result.json')
    for files in (manifest['files'], *(read_bound(path)[0]['files'] for path in set(records))):
        for name, pin in files.items():
            path = raw / name
            require(not Path(name).is_absolute() and '..' not in Path(name).parts
                    and (name in mappings or any(name.startswith(prefix) for prefix in allowed))
                    and path.resolve() == path and PARENT.valid_sha(pin),
                    'out-of-scope, unpinned, or noncanonical pilot evidence: ' + name)


def verify_admission(deps, folder, deployment, plans, seal, seal_sha, *, now_ns):
    pilot, pilot_sha = plans['pilot']
    _, held_sha = plans['held']
    manifest, manifest_sha = read_bound(folder / 'pilot-manifest.json')
    bind = dict(study=STUDY, seal_sha256=seal_sha, held_plan_sha256=held_sha)
    require(all(manifest[key] == value for key, value in bind.items())
            and manifest['admission_sha256'] is None and manifest['stage'] == 'pilot'
            and manifest['complete'] is True and manifest['error'] is None
            and manifest['plan_sha256'] == pilot_sha
            and manifest['deployment_sha256'] == pilot['deployment_sha256']
            and REPLAY.in_order(seal['sealed_ns'], manifest['started_ns'], manifest['finished_ns'], now_ns),
            'closed pilot does not bind the prospectively sealed held plan')
    admission, admission_sha = read_bound(folder / 'pilot-admission.json')
    report, report_sha = read_bound(folder / 'pilot-replay.json')
    expected = dict(schema=1, **bind, method=ADMISSION_METHOD, passed=True, pilot_plan_sha256=pilot_sha,
                    pilot_manifest_sha256=manifest_sha, pilot_replay_sha256=report_sha)
    require(set(admission) == {*expected, 'admitted_ns'}
            and all(type(admission[key]) is type(value) and admission[key] == value for key, value in expected.items())
            and manifest['finished_ns'] < REPLAY.ns(admission['admitted_ns']) <= now_ns,
            'held requires a prospective, hash-bound independent pilot admission')
    require(type(report['schema']) is int and report['schema'] == 1
            and all(report[key] == value for key, value in bind.items())
            and report['method'] == ADMISSION_METHOD and report['stage'] == 'pilot'
            and report['stamp'] == pilot['stamp'] and report['plan_sha256'] == pilot_sha
            and report['deployment_sha256'] == pilot['deployment_sha256'] and report['manifest_sha256'] == manifest_sha
            and PARENT.valid_sha(report['reducer_sha256']) and report['manifest_error'] is None
            and report['integrity_errors'] == [] and report['passed'] is True
            and report['operational_gates_passed'] is True
            and [entry['row'] for entry in report['cells']] == pilot['rows']
            and all(entry['operational_gate'] is True for entry in report['cells']),
            'independent replay did not pass the sealed operational pilot')
    run = folder / 'pilot'
    verify_evidence_scope(deps, run, pilot, manifest)
    PARENT.verify_pilot_manifest(deps, folder, pilot, pilot_sha, manifest)
    for row in pilot['rows']:
        if row['role'] == 'pulse':
            cell = run / 'cells' / row['case']
            captured = REPLAY.read(cell / 'result.json')['captured']
            verify_pulse_pair(deps, cell, row, deployment, captured)
    return admission_sha


def acquire(deps, stage_name, held_stamp, expected_plan_sha):
    remote = deps.R
    folder = directory_for(deps, held_stamp)
    run = folder / stage_name
    require(not os.path.lexists(run), 'acquisition already attempted for this stamp')
    deployment, plans, seal, seal_sha = load_frozen(deps, folder)
    plan, plan_sha = plans[stage_name]
    require(PARENT.valid_sha(expected_plan_sha) and plan_sha == expected_plan_sha, 'wrong prospective plan digest')
    admission_sha = None
    if stage_name == 'held':
        admission_sha = verify_admission(deps, folder, deployment, plans, seal, seal_sha, now_ns=time.time_ns())

    remote.check_live()
    driver = collector()
    run.mkdir(mode=0o700, exist_ok=False)
    started = time.time_ns()
    outcomes = []
    error = None
    try:
        os.environ.update(JUNCTION_WORKER_OUTPUT='file', JUNCTION_BE_QDELAY='1')
        driver.assert_idle(deps, run / 'inventory-before.json')
        for _, batch in groupby(plan['rows'], lambda row: row['epoch'] or row['case']):
            driver.collect_epoch(deps, run, plan, plan_sha, deployment, list(batch), outcomes)
    except BaseException as exc:
        error = f'{type(exc).__name__}: {exc}'
        raise
    finally:
        try:
            driver.assert_idle(deps, run / 'inventory-after.json')
        except Exception as exc:
            error = f'{error}; final inventory: {exc}' if error else str(exc)
        manifest = dict(schema=1, study=STUDY, stage=stage_name, plan_sha256=plan_sha,
                        deployment_sha256=plan['deployment_sha256'], seal_sha256=seal_sha,
                        held_plan_sha256=seal['held_plan_sha256'], admission_sha256=admission_sha,
                        started_ns=started, finished_ns=time.time_ns(),
                        complete=error is None and len(outcomes) == len(plan['rows'])
                        and all(row['complete'] for row in outcomes),
                        outcomes=outcomes, error=error, files=driver.manifest_pins(deps, run))
        path = folder / (stage_name + '-manifest.json')
        driver.save(path, manifest)
        print(json.dumps(dict(action=stage_name, complete=manifest['complete'], error=error,
                              acquired=len(outcomes), planned=len(plan['rows']),
                              manifest=str(path), manifest_sha256=driver.digest(path)), sort_keys=True), flush=True)
    return 0 if manifest['complete'] else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog=ADMISSION_HELP,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    actions = parser.add_subparsers(dest='action', required=True)
    listing = actions.add_parser('order', help='print the frozen rows without host access')
    listing.add_argument('stage', choices=tuple(SEEDS))
    listing.add_argument('stamp')
    staging = actions.add_parser('stage', help='seal both plans and deploy the generated actor')
    staging.add_argument('pilot_stamp')
    staging.add_argument('held_stamp')
    for name in SEEDS:
        command = actions.add_parser(name, help=f'acquire the sealed {name} rows')
        command.add_argument('held_stamp')
        command.add_argument('--plan-sha256', required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == 'order':
            print(json.dumps(order(args.stage, args.stamp), indent=2))
            return 0
        stamp(args.held_stamp, 'held')
        if args.action == 'stage':
            stamp(args.pilot_stamp, 'pilot')
            print(json.dumps(stage(dependencies(), args.pilot_stamp, args.held_stamp), sort_keys=True))
            return 0
        require(PARENT.valid_sha(args.plan_sha256), 'expected a plan SHA-256')
        return acquire(dependencies(), args.action, args.held_stamp, args.plan_sha256)
    except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError,
            tarfile.TarError, RuntimeError) as exc:
        print(json.dumps(dict(action=args.action, error=str(exc)), sort_keys=True), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

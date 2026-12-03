#!/usr/bin/env python3
"""Stage, run and independently replay the control-first million-echo study."""

import argparse
import fcntl
import hashlib
import inspect
import linecache
from pathlib import Path
import sys
import time
from types import ModuleType
import uuid

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
WRAPPER = Path(__file__).resolve()
PARENT = HERE / 'admitted64.py'
PARENT_SHA = '2386c4de5adc0ebde4427648359aba42171fa6f72af217c9e30d652facea37d2'
METHOD = HERE / 'million-64.md'
METHOD_SHA = '78e6ef099544138e98b53e5ed33823c0d7abfa5dacf7d8bf3e56fcc09060ad60'
STUDY_NAME = 'million-64-16mib'
REMOTE = '/followup/echo-million64'
RATE, CONTROL_RATE = 1_000_000, 1_250_000
PHASE_LIMIT, TOTAL_LIMIT, SHARD_LIMIT = 6_250_000, 8_750_000, 781_250
GATE = 'continuation-gate.json'
HOST_COMMAND = 'artifacts/extension-2026-12-02/operations/host-command.py'


def load_parent():
    source = PARENT.read_bytes()
    if hashlib.sha256(source).hexdigest() != PARENT_SHA:
        raise ValueError(f'pinned input differs: {PARENT}')
    # The parent registers its generated dataclass module while constructing it.
    # Keep this profile private even if a caller has already imported admitted64.
    name = '_admitted64_profile'
    previous = sys.modules.get(name)
    parent = ModuleType('_million64_parent')
    parent.__file__ = str(PARENT)
    try:
        exec(compile(source, str(PARENT), 'exec'), vars(parent))
    finally:
        if previous is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous
    return parent


parent = load_parent()
study = parent.study
base = study.base
ROOT = base.ROOT / STUDY_NAME
FINISH_AT = base.LAUNCH_AT - 2 * 60
STAGE_SECONDS = 180
# The preceding 27 physical start-to-start intervals peaked below 72 s.
PHASE_SETUP_SECONDS = 150
CASE_SECONDS = 100
RECOVERY_SECONDS = 180
C_PATH = 'sharded/source/phase_engine.c'
FAST_PATH = 'bench/fast_client.py'
BUILDER_PATH = 'sharded/build_engine.py'
CLIENT_PATH = 'sharded/client.py'
C_GUARD = '    MAX_REQUESTS = 6250000,'
require = base.require
digest, canonical, pinned, change = study.digest, study.canonical, study.pinned, study.change


class Case(base.Case):
    @property
    def ident(self):
        return 'million64-' + super().ident

    @property
    def port(self):
        return 43700 + ('linux', *base.ARMS).index(self.mode) * 3 + self.rep


def schedule():
    for rep in (1, 2, 3):
        yield Case('linux', 64, CONTROL_RATE, rep)
    for rep, order in ((1, base.ARMS), (2, base.ARMS[::-1]), (3, base.ARMS)):
        for arm in order:
            yield Case(arm, 64, RATE, rep)


def generator():
    """Derive the new generator from the precise three admitted count guards."""
    files, _, old = parent.derive_generator()
    source = change(files[C_PATH].decode(), parent.C_ADMITTED, C_GUARD)
    files[C_PATH] = source.encode()
    fast = change(files[FAST_PATH].decode(), 'MAX_PHASE_REQUESTS = 4_500_000',
                  'MAX_PHASE_REQUESTS = 6_250_000')
    files[FAST_PATH] = change(fast, 'MAX_TOTAL_REQUESTS = 6_300_000',
                             'MAX_TOTAL_REQUESTS = 8_750_000').encode()

    original_builder = {}
    name = 'extensions/sharded/build_engine.py'
    exec(compile(pinned(study.REPO / name, study.SOURCE_PINS[name]), name, 'exec'), original_builder)
    generated = original_builder['_shard_source'](source) + study.C_PROOF
    require(digest(change(generated, C_GUARD, parent.C_ADMITTED).encode()) ==
            old['generated_c_sha256_before_receipt'], 'admitted generated source drift')
    new_sha, generated_sha = digest(files[C_PATH]), digest(generated.encode())
    for path in (BUILDER_PATH, CLIENT_PATH):
        text = change(files[path].decode(), old['phase_engine.c'], new_sha)
        files[path] = change(text, old['generated_c_sha256_before_receipt'], generated_sha).encode()
    files['provenance/million64.py'] = WRAPPER.read_bytes()
    files['provenance/million-64.md'] = pinned(METHOD, METHOD_SHA)
    return files, dict(old, **{'phase_engine.c': new_sha,
                              'build_engine.py': digest(files[BUILDER_PATH]),
                              'generated_c_sha256_before_receipt': generated_sha})


def specialize(function, substitutions):
    """Reuse checked functions with exact, single-occurrence substitutions."""
    source = inspect.getsource(function)
    for old, new in substitutions:
        source = change(source, old, new)
    filename = f'{WRAPPER} [{function.__name__}]'
    linecache.cache[filename] = (len(source), None, source.splitlines(keepends=True), filename)
    local = {}
    exec(compile(source, filename, 'exec'), function.__globals__, local)
    return local[function.__name__]


PYTHON_REJECTIONS = [[0, PHASE_LIMIT + 1], [TOTAL_LIMIT - PHASE_LIMIT + 1, PHASE_LIMIT],
                     [-1, PHASE_LIMIT], [0, -1], [0, 0]]
NATIVE_REJECTIONS = [[PHASE_LIMIT + 1, 1], [PHASE_LIMIT + 8, 8], [-1, 1]]


# The probe crosses the real argparse/produce boundary, then calls the real C
# entry for all eight workers without opening sockets or allocating a trial.
probe_source = inspect.getsource(parent.admission_probe)
old_tail = probe_source[probe_source.index('    for warmup, count, error in '):]
phase_error = f'warmup must be nonnegative, count must be positive, and each must be at most {PHASE_LIMIT}'
total_error = f'warmup and count together must be at most {TOTAL_LIMIT}'
rejections = list(zip(PYTHON_REJECTIONS, [phase_error, total_error, phase_error, phase_error, phase_error]))
new_tail = f'''
    import contextlib
    import io

    cli_rejected = []
    for (warmup, count), error in {rejections!r}:
        argv[argv.index('--warmup') + 1] = str(warmup)
        argv[argv.index('--count') + 1] = str(count)
        # Invalid commands must exit through the real CLI with the count error,
        # before reaching the same allocation tripwire as positive commands.
        stderr = io.StringIO()
        original_argv = sys.argv
        try:
            sys.argv = [str(root / 'sharded/client.py'), *argv]
            with contextlib.redirect_stderr(stderr):
                main()
        except SystemExit as exc:
            if exc.code != 1 or error not in stderr.getvalue():
                raise ValueError(f'wrong CLI rejection for {{warmup}}, {{count}}') from exc
        else:
            raise ValueError(f'CLI admitted invalid counts {{warmup}}, {{count}}')
        finally:
            sys.argv = original_argv
        cli_rejected.append([warmup, count])

    for count, shards in {NATIVE_REJECTIONS!r}:
        native(args, 0, count, 0, shards, False)
    return dict(cases=report, python_rejected=cli_rejected,
                native_rejected={NATIVE_REJECTIONS!r})
'''
admission_probe = specialize(parent.admission_probe, (
    ('(4500000, 6300000)', repr((PHASE_LIMIT, TOTAL_LIMIT))),
    ('max(windows) > 562500', f'max(windows) > {SHARD_LIMIT}'),
    ("entry = {'id': ident, 'total': args.warmup + args.count}",
     "entry = dict(id=ident, total=args.warmup + args.count, cpus=list(args.cpus),\n"
     "                     host=args.host, port=args.port, rate=args.rate)"),
    (old_tail, new_tail),
))


def probe_commands(hosts):
    dirs = {role: host['root'] + REMOTE + '/preflight' for role, host in hosts.items()}
    commands = []
    for case in schedule():
        argv = base.commands(case, hosts, dirs, 1, 1)['client']
        commands.append([case.ident, argv[argv.index('--host'):]])
    return commands


def expected_admission():
    return dict(cases=[dict(id=case.ident, total=7 * case.rate, cpus=list(range(2, 10)),
                            host='10.10.1.1', port=case.port, rate=case.rate,
                            warmup=[2 * case.rate, 2 * case.rate // 8],
                            measure=[5 * case.rate, 5 * case.rate // 8]) for case in schedule()],
                python_rejected=PYTHON_REJECTIONS, native_rejected=NATIVE_REJECTIONS)


def recipe(files):
    derived, expected = generator()
    require(files == derived, 'generator differs from pinned derivation')
    return dict(parent.original_recipe(files), phase_limit=PHASE_LIMIT, total_limit=TOTAL_LIMIT,
                max_rows_per_shard=SHARD_LIMIT, admitted_build=expected,
                preflight_entry_sha256=digest(inspect.getsource(admission_probe).encode()))


def prefix(host, files):
    return host['root'] + REMOTE + '-generator/' + digest(canonical(recipe(files)))


parent.admission_probe = admission_probe
parent.expected_admission = expected_admission
parent.probe_commands = probe_commands
parent.PHASE_LIMIT, parent.TOTAL_LIMIT = PHASE_LIMIT, TOTAL_LIMIT
study.__file__ = str(WRAPPER)
study.SOURCE_PINS.update({
    'extensions/sharded/admitted64.py': PARENT_SHA,
    'extensions/sharded/million-64.md': METHOD_SHA,
})
study.schedule = schedule
study.generator = generator
study.recipe = recipe
study.prefix = prefix
study.probe_commands = probe_commands
study.admission_probe = admission_probe

original_plan = specialize(study.plan, ((
    '        pinned(REPO / name, sha)',
    '        if name != offline_host_command or (REPO / name).is_file():\n'
    '            pinned(REPO / name, sha)',
),))
study.offline_host_command = HOST_COMMAND
original_trial_record = specialize(study.trial_record, (('/followup/echo-admitted64/', REMOTE + '/'),))


def plan(files):
    return dict(original_plan(files), finish_target=FINISH_AT,
                phase_budget_seconds=dict(stage=STAGE_SECONDS, setup=PHASE_SETUP_SECONDS,
                                          per_case=CASE_SECONDS, recovery=RECOVERY_SECONDS))


def trial_record(case, sequence, hosts, identity, stage, context, scheduler, token, started, root):
    trial = original_trial_record(case, sequence, hosts, identity, stage, context, scheduler,
                                  token, started, root)
    if case.mode != 'linux':
        trial['continuation_gate_sha256'] = base.sha(root / GATE)
    return trial


study.plan = plan
study.trial_record = trial_record


def fits(seconds, now=None):
    now = time.time() if now is None else now
    return now + seconds < FINISH_AT and base.can_start(now, seconds)


def live_budget(phase, seconds):
    require(fits(seconds), f'{phase}: insufficient time before physical finish target/cutoffs')


study.live_budget = live_budget
study.build_on_client = specialize(study.build_on_client, ((
    "    guard()\n    print(json.dumps(dict(build=proof",
    "    if {name: sha(path / name) for name in files} != files:\n"
    "        raise SystemExit('staged input changed during admission check')\n"
    "    guard()\n    print(json.dumps(dict(build=proof",
),))
stage = specialize(study.stage, (
    ("    base.require(base.can_start(time.time(), 120), 'stage cutoff reached')",
     f"    live_budget('stage', {STAGE_SECONDS})"),
    ("    _, stack, remote = live_helpers(hosts)",
     "    live_budget('stage deployment', 120)\n    _, stack, remote = live_helpers(hosts)"),
    ("    remote.get(host, ['python3', '-I', '-B', '-c', program, 'prepare', *args])",
     "    live_budget('stage upload', 95)\n"
     "    remote.get(host, ['python3', '-I', '-B', '-c', program, 'prepare', *args])"),
    ("        remote.upload(host, root / 'generator' / name, target + '/' + name, sha)",
     "        live_budget('stage upload', 82)\n"
     "        remote.upload(host, root / 'generator' / name, target + '/' + name, sha)"),
    ("    built = json.loads(remote.get(", "    live_budget('stage build', 82)\n"
     "    built = json.loads(remote.get("),
))


def cases_for(phase):
    return [(seq, case) for seq, case in enumerate(schedule(), 1)
            if (case.mode == 'linux') == (phase == 'controls')]


def closure_time(closed, trial, hosts):
    finished, seals = closed['finished'], closed['sealed']
    require(type(finished) in (int, float) and trial['started'] < finished < base.STOP_AT,
            'invalid trial closure chronology')
    require(set(seals) == set(base.ROLES) and all(
        seals[role]['unit_empty'] is True and seals[role]['unit'] == trial['unit']
        and seals[role]['boot'] == hosts[role]['boot']
        and type(seals[role]['monotonic_ns']) is int and seals[role]['monotonic_ns'] > 0
        for role in base.ROLES),
        'closure lacks both boot-bound unit seals')
    return finished


def check_seal_timing(capture, launches, seals):
    # Compare each role only within its own boot. The pinned Linux launcher,
    # seal, Python producer and C sender all use CLOCK_MONOTONIC.
    for role in base.ROLES:
        require(launches[role]['monotonic_ns'] < seals[role]['monotonic_ns'],
                f'{role}: seal did not follow launch')
    meta = base.load(capture / 'client/raw/metadata.json')
    require(meta['environment']['platform'] == 'linux'
            and meta['environment']['socketpair_fixture'] is False
            and meta['raw_rows']['clock'] == 'CLOCK_MONOTONIC',
            'client phase clock does not match the Linux launch and seal clock')
    previous_done = launches['client']['monotonic_ns']
    client_seal = seals['client']['monotonic_ns']
    for phase in meta['phases']:
        name = phase['name']
        epoch, done = phase['epoch_ns'], phase['all_workers_done_ns']
        require(type(epoch) is int and type(done) is int
                and previous_done <= epoch <= done < client_seal,
                f'client {name}: phase execution falls outside its launch/seal window')
        for shard in phase['shards']:
            stats = shard['engine_stats']
            elapsed = stats['elapsed_ns']
            entry, returned = shard['native_entry_ns'], shard['native_return_ns']
            require(all(type(t) is int for t in (elapsed, entry, returned)) and elapsed > 0
                    and stats['start_ns'] == epoch
                    and previous_done <= entry <= epoch + elapsed <= returned <= done,
                    f"client {name} shard {shard['shard_id']}: invalid native execution window")
        previous_done = done


def rows_for(root, cases, hosts, identity, stage_record):
    auditors = study.private_auditors()
    rows = []
    previous_close = 0
    for seq, case in cases:
        folder = root / case.ident
        row = study.replay_case(folder, case, seq, hosts, identity, stage_record, auditors)
        finish = None
        closed = None
        try:
            if (folder / 'closed.json').exists():
                # A bad raw file disqualifies its own trial. The separate seals
                # still establish when the next trial could legally start.
                closed = base.load(folder / 'closed.json')
                finish = closure_time(closed, base.load(folder / 'intent.json'), hosts)
                row['finished'] = finish
            if row['status'] != 'unstarted':
                start = row.get('started')
                require(type(start) in (float, int) and previous_close is not None
                        and previous_close <= start, 'missing or unfinished predecessor')
        except study.REPLAY_ERRORS as error:
            row.update(observed_status=row['status'], status='chronology_failed', valid=False,
                       chronology_error=base.describe_error(error))
            finish = None
        previous_close = finish
        if finish is not None and 'launches' in row:
            try:
                check_seal_timing(folder / row['capture'], row['launches'], closed['sealed'])
            except study.REPLAY_ERRORS as error:
                row.update(observed_status=row['status'], status='chronology_failed', valid=False,
                           chronology_error=base.describe_error(error))
        rows.append(row)
    return rows


def qualified_control(row):
    return row['status'] == 'sustained' and row.get('physical_clean') is True and base.reserve(row)


def control_inputs(root, rows):
    require(len(rows) == 3 and all(map(qualified_control, rows)),
            'continuation requires three fresh raw-verified Linux controls with 125% headroom')
    return dict(staged_plan_sha256=base.sha(root / 'staged-plan.json'),
                controls=[dict(id=row['id'], closure_sha256=base.sha(root / row['id'] / 'closed.json'))
                          for row in rows])


def verify_gate(root, rows):
    controls = control_inputs(root, rows)
    gate = base.load(root / GATE)
    verified = gate['verified_at']
    require(type(verified) in (float, int) and rows[-1]['finished'] <= verified
            and base.can_start(verified, 0)
            and gate == dict(controls, verified_at=verified), 'invalid continuation gate')
    return verified


def replay_rows(root, hosts, identity, stage_record):
    controls = rows_for(root, cases_for('controls'), hosts, identity, stage_record)
    treatments = rows_for(root, cases_for('continuation'), hosts, identity, stage_record)
    if any(row['status'] != 'unstarted' for row in treatments):
        try:
            verified = verify_gate(root, controls)
            require(treatments[0].get('started', 0) >= verified, 'gate did not precede first treatment')
        except study.REPLAY_ERRORS as error:
            for row in treatments:
                if row['status'] != 'unstarted':
                    row.update(observed_status=row['status'], status='continuation_gate_failed',
                               valid=False, gate_error=base.describe_error(error))
    return controls + treatments


def endpoints(rows):
    lookup = {(row['mode'], row['rep']): row for row in rows}
    refs = [lookup.get(('linux', rep), {'status': 'unstarted'}) for rep in (1, 2, 3)]
    support = sum(map(qualified_control, refs))
    report = {}
    for arm in base.ARMS:
        trials = [lookup.get((arm, rep), {'status': 'unstarted'}) for rep in (1, 2, 3)]
        sustained = sum(r['status'] == 'sustained' and r.get('physical_clean') is True
                        and base.sustainable(r) for r in trials)
        adverse = sum(r['status'] == 'measured_adverse' and r.get('physical_clean') is True
                      and base.adverse(r) for r in trials)
        lower = RATE if support == sustained == 3 else None
        high = RATE if support == adverse == 3 else None
        report[arm] = dict(rate=RATE, lower=lower, adverse_high=high, strict_bracket=None,
                           complete=sum(r.get('complete') is True for r in trials),
                           sustainable=sustained, adverse=adverse, reserve_rate=CONTROL_RATE,
                           reserve_support=support, trials=[r['status'] for r in trials],
                           reserves=[r['status'] for r in refs])
    return report


study.endpoints = endpoints
study.replay_rows = replay_rows
replay = specialize(study.replay, ((
    "    auditors = private_auditors()\n"
    "    rows = [replay_case(root / case.ident, case, seq, hosts, identity, stage, auditors)\n"
    "            for seq, case in enumerate(schedule(), 1)]",
    "    rows = replay_rows(root, hosts, identity, stage)",
),))


def ledger(root, cases, hosts, identity, stage_record, *, previous_close=0):
    """Allow only a closed prefix, at most one pending intent, and a fresh suffix."""
    pending, remaining = None, []
    for seq, case in cases:
        folder = root / case.ident
        if not (folder / 'intent.json').exists():
            require(not (folder / 'closed.json').exists(), 'closure without trial intent')
            remaining.append((seq, case))
            continue
        require(not remaining and pending is None, 'trial ledger has a missing or pending predecessor')
        trial = base.load(folder / 'intent.json')
        study.check_intent(case, seq, trial, hosts, identity, stage_record, root)
        require(previous_close <= trial['started'], 'out-of-order trial intent')
        if not (folder / 'closed.json').is_file():
            pending = folder, trial
        else:
            previous_close = closure_time(base.load(folder / 'closed.json'), trial, hosts)
    return pending, remaining


def restore_linux(root, hosts, stack):
    now = time.time()
    if now < base.LAUNCH_AT and now + RECOVERY_SECONDS < base.STOP_AT:
        study.idle(root, hosts, stack, 'rollback-inventory')
        stack.transition('linux')
        study.idle(root, hosts, stack, 'final-inventory')
    else:
        base.event(root, 'restore-cutoff', dict(last_launch=base.LAUNCH_AT, stop=base.STOP_AT))


def acquire(phase, root, hosts, identity, stage_record):
    cases = cases_for(phase)
    junction = phase == 'continuation'
    verified = 0
    if junction:
        controls = rows_for(root, cases_for('controls'), hosts, identity, stage_record)
        evidence = control_inputs(root, controls)
        if not (root / GATE).exists():
            require(not any((root / case.ident).exists() for _, case in cases),
                    'existing Junction evidence without a prospective gate')
            live_budget(phase, PHASE_SETUP_SECONDS + CASE_SECONDS * len(cases))
            now = time.time()
            require(controls[-1]['finished'] <= now, 'Linux closure later than controller clock')
            study.archive_input(root / GATE, canonical(dict(evidence, verified_at=now)))
        verified = verify_gate(root, controls)
        require(verified <= time.time(), 'continuation gate later than controller clock')
    else:
        require(not any((root / case.ident).exists() for _, case in cases_for('continuation')),
                'existing Junction evidence precludes further controls')

    pending, remaining = ledger(root, cases, hosts, identity, stage_record, previous_close=verified)
    if pending is None and not remaining:
        return
    if pending is not None:
        now = time.time()
        require(now < base.LAUNCH_AT and now + RECOVERY_SECONDS < base.STOP_AT,
                'pending capture would exceed live recovery cutoffs')
        _, stack, _ = study.live_helpers(hosts)
        study.close_trial(root, *pending, hosts, same_window=False)
        if junction and not remaining:
            restore_linux(root, hosts, stack)
    if not remaining:
        return

    def budget(prep, count):
        live_budget(phase, prep + CASE_SECONDS * count)

    budget(PHASE_SETUP_SECONDS, len(remaining))
    configs, stack, _ = study.live_helpers(hosts)
    target = 'junction' if junction else 'linux'
    study.idle(root, hosts, stack, target + '-inventory')
    context = study.check_deployment(root, hosts, identity, stage_record)
    budget(145, len(remaining))
    try:
        if junction:
            with configs.phase('fast10'):
                pass
        budget(30, len(remaining))
        with stack.period(target):
            scheduler = base.load(base.run_case.ops / 'current-scheduler.json') if junction else None
            for index, (seq, case) in enumerate(remaining):
                count = len(remaining) - index
                budget(0, count)
                before = base.probe(hosts, scheduler)
                base.check_probe(hosts, target, scheduler, before)
                ports = study.refined.collect_ports(hosts)
                started = time.time()
                require(fits(CASE_SECONDS * count, started), 'remaining phase no longer fits before launch')
                token = uuid.uuid4().hex
                trial = trial_record(case, seq, hosts, identity, stage_record, context, scheduler,
                                     token, started, root)
                require(all(trial['ssh_argv'][role] == base.run_case.ssh(role, trial['launch_argv'][role])
                            for role in base.ROLES), 'SSH command drift')
                folder = root / case.ident
                folder.mkdir(mode=0o700, exist_ok=True)
                base.once(folder / 'intent.json', trial)
                try:
                    base.once(folder / 'before.json', before)
                    base.once(folder / 'ports-before.json', ports)
                    base.run_workload(case, folder, trial)
                finally:
                    study.close_trial(root, folder, trial, hosts, same_window=True)
                print(case.ident, 'sealed and archived', flush=True)
    finally:
        if junction:
            restore_linux(root, hosts, stack)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('plan', 'stage', 'controls', 'continuation', 'replay'))
    parser.add_argument('--root', type=Path, default=ROOT, help='alternate archive location for replay')
    parser.add_argument('--stage-sha256', help='externally retained observed_stage_sha256 from stage stdout')
    args = parser.parse_args()
    require(__debug__, 'assertions are required by the frozen study')
    root = args.root.resolve()
    if args.action in ('controls', 'continuation', 'replay'):
        parent.require_observed_stage(root, args.stage_sha256)
    elif args.stage_sha256 is not None:
        parser.error('stage hash applies to controls, continuation or replay')
    if args.action != 'replay' and root != ROOT:
        parser.error('only replay accepts an alternate root')
    files, expected = generator()
    if args.action == 'plan':
        print(canonical(plan(files)).decode(), end='')
        return
    if args.action == 'replay':
        print(replay(root, files, expected))
        return

    for name, sha in study.LIVE_PINS.items():
        pinned(study.REPO / name, sha)
    if args.action == 'stage':
        live_budget('stage', STAGE_SECONDS)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / '.operator.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            hosts, identity, vanilla = study.campaign_inputs(root, files, initialize=args.action == 'stage')
            if args.action == 'stage':
                record = stage(root, hosts, identity, vanilla, files, expected)
                print(record['prefix'])
                print('observed_stage_sha256', base.sha(root / 'staged-plan.json'), flush=True)
            else:
                parent.require_observed_stage(root, args.stage_sha256)
                record = study.load_stage(root, hosts['client'], files, expected, vanilla)
                acquire(args.action, root, hosts, identity, record)
        except (KeyboardInterrupt, *study.REPLAY_ERRORS) as error:
            base.event(root, 'campaign-error', base.describe_error(error))
            raise


if __name__ == '__main__':
    main()

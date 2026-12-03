"""Generate the Redis scheduling supervisor from the byte-pinned original."""

import argparse
import hashlib
from pathlib import Path


ORIGINAL_SHA256 = 'e03d78172a3562adb861c84e6abb2f1b73939423c66218927b2d8d58f8e4a713'

SCHEDULING_HELPERS = '''def check_user():
    try:
        uid = pwd.getpwnam('jahnke').pw_uid
    except KeyError as error:
        raise EpochError('expected local user jahnke') from error
    require(uid != 0 and os.getuid() == os.geteuid() == uid,
            'run as the ordinary user jahnke')


def check_scheduling_host(cpu, evidence):
    require(cpu == REDIS_CPU, f'Redis must run on CPU {REDIS_CPU}')
    supervisor = evidence['supervisor_scheduling'] = {}
    supervisor['policy'] = os.sched_getscheduler(0)
    supervisor['priority'] = os.sched_getparam(0).sched_priority
    supervisor['affinity'] = evidence['allowed_cpus']
    supervisor['rtprio_limit'] = list(resource.getrlimit(resource.RLIMIT_RTPRIO))
    require(supervisor['policy'] == os.SCHED_OTHER and supervisor['priority'] == 0,
            'supervisor must run under OTHER/0')
    require(supervisor['affinity'] == [0], 'supervisor must be pinned to CPU 0')
    require(supervisor['rtprio_limit'] == [1, 1], 'supervisor RLIMIT_RTPRIO must be 1:1')
    kernel = PROC / 'sys/kernel'
    throttle = evidence['rt_throttle'] = {}
    throttle['runtime_us'] = int((kernel / 'sched_rt_runtime_us').read_text())
    throttle['period_us'] = int((kernel / 'sched_rt_period_us').read_text())
    require(0 < throttle['runtime_us'] < throttle['period_us'],
            'kernel RT throttle requires 0 < sched_rt_runtime_us < sched_rt_period_us')


def scheduling_prefix(policy):
    return [CHRT, '-r', '1'] if policy == 'rr' else [CHRT, '-o', '0']


def task_stat(path, tid):
    # Fields after comm start at field 3. comm can include spaces and parentheses.
    head, tail = (path / 'stat').read_text().rsplit(')', 1)
    label, opening, _ = head.partition(' (')
    fields = tail.split()
    require(opening and label == str(tid) and len(fields) >= 39,
            f'invalid proc stat for TID {tid}')
    require(fields[0] not in ('Z', 'X', 'x'), f'TID {tid} is no longer live')
    start_ticks = int(fields[19])
    require(start_ticks > 0, f'invalid start ticks for TID {tid}')
    return dict(start_ticks=start_ticks, priority=int(fields[37]), policy=int(fields[38]))


def observe_threads(pid, settings, sample):
    taskdir = PROC / str(pid) / 'task'
    tids = sample['tids'] = sorted(int(task.name) for task in taskdir.iterdir())
    threads = sample['threads']
    for tid in tids:
        stats = threads[str(tid)] = task_stat(taskdir / str(tid), tid)
        stats['affinity'] = sorted(os.sched_getaffinity(tid))
    for tid in tids:
        current = task_stat(taskdir / str(tid), tid)
        if any(threads[str(tid)][key] != value for key, value in current.items()):
            sample['changed_stat'] = dict(tid=tid, **current)
            raise EpochError(f'TID {tid} changed during scheduling sample')
    sample['end_tids'] = sorted(int(task.name) for task in taskdir.iterdir())
    require(sample['end_tids'] == tids, 'Redis thread set changed during scheduling sample')
    # Stock Redis has the main/I/O threads, three BIO threads and a jemalloc
    # background thread. io_threads includes the main thread.
    expected_count = settings['io_threads'] + 4
    require(pid in tids and len(tids) == expected_count,
            f'expected leader and {expected_count} Redis tasks, found {tids}')
    expected = (os.SCHED_RR, 1) if settings['foreground_policy'] == 'rr' else (os.SCHED_OTHER, 0)
    for tid, stats in threads.items():
        require((stats['policy'], stats['priority']) == expected,
                f'TID {tid} policy/priority differs from {expected}: {stats}')
        require(stats['affinity'] == [REDIS_CPU],
                f'TID {tid} affinity differs from CPU {REDIS_CPU}: {stats}')


def sample_scheduling(pid, state):
    scheduling = state['scheduling']
    samples = scheduling['samples']
    sample = dict(start_ns=time.monotonic_ns(), threads={})
    previous_ns = scheduling['last_ns']
    samples.append(sample)
    scheduling['qualified'] = False
    try:
        try:
            observe_threads(pid, state['settings'], sample)
            threads = sample['threads']
            if len(samples) == 1:
                process = state['process']
                require(threads[str(pid)]['start_ticks'] == process['start_ticks'],
                        'Redis leader start ticks changed during readiness verification')
                require(threads.keys() == process['thread_affinity'].keys(),
                        'Redis thread set changed during readiness verification')
            else:
                first = samples[0]['threads']
                require(threads.keys() == first.keys(), 'Redis thread set changed since readiness')
                for tid in first:
                    require(threads[tid]['start_ticks'] == first[tid]['start_ticks'],
                            f'TID {tid} start ticks changed since readiness')
        finally:
            observed_ns = sample['monotonic_ns'] = time.monotonic_ns()
            scheduling['last_ns'] = observed_ns
            if previous_ns is None:
                scheduling['first_ns'] = observed_ns
            else:
                scheduling['max_gap_ns'] = max(scheduling['max_gap_ns'], observed_ns - previous_ns)
        require(0 <= observed_ns - sample['start_ns'] <= MAX_SAMPLE_GAP_NS,
                'Redis scheduling sample exceeded one second')
        if previous_ns is not None:
            # Bound the gap for every TID even if individual reads take time.
            require(previous_ns <= sample['start_ns']
                    and observed_ns - samples[-2]['start_ns'] <= MAX_SAMPLE_GAP_NS,
                    'Redis scheduling sample gap exceeded one second')
    except Exception as error:
        sample['error'] = f'{type(error).__name__}: {error}'
        raise
    scheduling['qualified'] = True


'''


def splice(source, anchor, replacement):
    count = source.count(anchor)
    if count != 1:
        raise ValueError(f'expected one anchor, found {count}: {anchor!r}')
    return source.replace(anchor, replacement, 1)


def derive(original):
    digest = hashlib.sha256(original).hexdigest()
    if digest != ORIGINAL_SHA256:
        raise ValueError(f'expected original SHA-256 {ORIGINAL_SHA256}, got {digest}')
    source = original.decode('utf-8')
    edits = (
        (
            '''Run as an ordinary user:
    python3 host_redis.py EPOCH PORT SECONDS CPU [--threads N]

EPOCH is 1–76 ASCII letters, digits, underscores or hyphens, starting with a
letter or digit. PORT is 42000–47999 and SECONDS is 15–1800. Use CPU 4 for
the normal experiment. Each explicit CPU 4–7 selects one CPU for all
threads of that instance. N is 1 (default) or 4 Redis I/O threads, with
the stock write-only threading setting.''',
            '''Run as jahnke under OTHER/0 on CPU 0 with RLIMIT_RTPRIO 1:1:
    python3 host_redis_rr.py EPOCH PORT SECONDS 4 [--threads N] --foreground-policy {other,rr}

EPOCH is 1–76 ASCII letters, digits, underscores or hyphens, starting with a
letter or digit. PORT is 42000–47999 and SECONDS is 15–1800. Redis inherits
OTHER/0 or RR/1 on CPU 4. N is 1 (default) or 4 I/O threads for writes.''',
        ),
        ('import platform\n', 'import platform\nimport pwd\n'),
        ('import re\n', 'import re\nimport resource\n'),
        (
            "TASKSET = '/usr/bin/taskset'\n",
            """TASKSET = '/usr/bin/taskset'
CHRT = '/usr/bin/chrt'
REDIS_CPU = 4
SAMPLE_INTERVAL_NS = 500_000_000
MAX_SAMPLE_GAP_NS = 1_000_000_000
""",
        ),
        ('def parse_args(argv=None):\n', SCHEDULING_HELPERS + 'def parse_args(argv=None):\n'),
        (
            "description=__doc__.split('\\n\\n')[0])",
            "description=__doc__.split('\\n\\n')[0], allow_abbrev=False)",
        ),
        (
            """    parser.add_argument('cpu', type=int, choices=range(4, 8))
    parser.add_argument('--threads', type=int, choices=(1, 4), default=1)
""",
            """    parser.add_argument('cpu', type=int, choices=(REDIS_CPU,))
    parser.add_argument('--threads', type=int, choices=(1, 4), default=1)
    parser.add_argument('--foreground-policy', choices=('other', 'rr'), required=True)
""",
        ),
        (
            """    require(cpu in evidence['allowed_cpus'], f'CPU {cpu} unavailable to supervisor')
""",
            """    check_scheduling_host(cpu, evidence)
""",
        ),
        (
            """    next_update = started
    seen_ready = False
""",
            """    next_update = started
    seen_ready = False
    scheduling = state['scheduling']
""",
        ),
        (
            """            if (folder / 'stop').exists():
                require(seen_ready, 'stop requested before verified readiness')
                return
""",
            """            if (folder / 'stop').exists():
                require(seen_ready, 'stop requested before verified readiness')
                sample_scheduling(child.pid, state)
                require(not exited(child), 'Redis exited during final scheduling verification')
                require(not stop_signal, f'supervisor received {stop_signal}')
                if time.monotonic() >= deadline or time.time() + CLEANUP_BUDGET >= CUTOFF:
                    state['reason'] = 'watchdog'
                    raise EpochError('epoch watchdog expired')
                return
            if seen_ready and time.monotonic_ns() - scheduling['last_ns'] >= SAMPLE_INTERVAL_NS:
                sample_scheduling(child.pid, state)
""",
        ),
        (
            """                    require(not exited(child), 'Redis exited during verification')
                    require(time.monotonic() < startup_deadline, 'Redis verification timed out')
                    dump(folder / 'process.json', state['process'])
""",
            """                    sample_scheduling(child.pid, state)
                    require(not exited(child), 'Redis exited during verification')
                    require(time.monotonic() < startup_deadline, 'Redis verification timed out')
                    dump(folder / 'process.json', dict(state['process'], settings=state['settings'],
                                                       scheduling=scheduling))
""",
        ),
        (
            """                               io_threads=args.threads, options=options),
                 reason=None, returncode=None, pid=None, host={}, software={},
""",
            """                               io_threads=args.threads, options=options,
                               foreground_policy=args.foreground_policy),
                 scheduling=dict(samples=[], first_ns=None, last_ns=None, max_gap_ns=0,
                                 qualified=False),
                 reason=None, returncode=None, pid=None, host={}, software={},
""",
        ),
        (
            """            argv = [TASKSET, '-c', str(args.cpu), *loader_env, *redis_argv]
""",
            """            argv = [TASKSET, '-c', str(args.cpu), *scheduling_prefix(args.foreground_policy),
                    *loader_env, *redis_argv]
""",
        ),
        (
            """        state.update(phase='finished', finished=timestamps())
""",
            """        scheduling = state['scheduling']
        scheduling['qualified'] = (scheduling['qualified'] and state['reason'] == 'requested'
                                   and not state['errors'])
        state.update(phase='finished', finished=timestamps())
""",
        ),
        (
            """        require(os.getuid() != 0 and os.geteuid() != 0, 'run as an ordinary user')
""",
            """        check_user()
""",
        ),
    )
    for anchor, replacement in edits:
        source = splice(source, anchor, replacement)
    result = source.encode('utf-8')
    compile(result, 'host_redis_rr.py', 'exec')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('original', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    try:
        result = derive(args.original.read_bytes())
        if args.output.exists() and args.output.samefile(args.original):
            raise ValueError('output must be distinct from the pinned original')
        args.output.write_bytes(result)
    except (OSError, ValueError, SyntaxError) as error:
        parser.exit(1, f'{parser.prog}: {error}\n')


if __name__ == '__main__':
    main()

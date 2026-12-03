"""CPU 4 diagnostics. Run under sudo taskset -c 0.

Optional followup/jfocus-pins.json holds one {path, sha256} runtime pin.
The absolute path must be canonical and inside the reserved server root.
"""
import argparse
import datetime
import fcntl
import hashlib
import json
import os
import pwd
import re
import signal
import stat
import subprocess
import time
from pathlib import Path

ROOT = Path('/users/jahnke/junction-dec02-stretch-329924/server')
PROC = Path('/proc')
BOOT = '55c9e9ad-ad82-4822-b0e4-807c6e312591'
LAUNCH = datetime.datetime.fromisoformat('2026-12-03T07:15:00-05:00').timestamp()
OFF = datetime.datetime.fromisoformat('2026-12-03T07:30:00-05:00').timestamp()
RUNTIME = 'baseline/build/junction/junction_run'
IOKERNEL = 'baseline/lib/caladan/iokerneld'
MEMCACHED = 'followup/service-bin/usr/bin/memcached'
PINS = {
    RUNTIME: 'eaf203630148a39939924356d03314f597a54ac35ebd4148575619060d839d03',
    IOKERNEL: '79f43446fe6906a70e5723a68f836ce202760f37627b40ec4673abd2c0f7bb45',
    MEMCACHED: 'ba575ab46a8c71dc4bd3238e98c1739e84b5403504e9c62588940e41a214fcc1',
}
IAS = ['ias', 'nobw', 'noht', 'no_hw_qdel', 'numanode', '-1', '2,3,4',
       'nicpci', '0000:41:00.0']
WORKERS = {'followup/verified_compress_stream', 'followup/verified_compress'}
PERF = '/usr/bin/perf'
ENV = dict(PATH='/usr/sbin:/usr/bin:/sbin:/bin', LC_ALL='C', PERF_CONFIG='/dev/null',
           PERF_CONFIG_NOGLOBAL='1', PERF_CONFIG_NOSYSTEM='1')
NS = 1_000_000_000
STARTUP = 7
LEAD_NS = NS // 4
FLUSH = 5
DECODE = 20

# perf runs this workload after enabling its events. Both workloads wait for
# the same immutable schedule, and exit by themselves after marking its end.
WORKLOAD = """import json, os, sys, time
from pathlib import Path
folder, gate = map(Path, sys.argv[1:3])
deadline = int(sys.argv[3])
def mark(name):
    p = folder / (name + '.json')
    tmp = p.with_suffix('.tmp')
    tmp.write_text(json.dumps(dict(pid=os.getpid(), monotonic_ns=time.monotonic_ns())))
    tmp.rename(p)
def sleep_to(target):
    while (remaining := target - time.monotonic_ns()) > 0:
        time.sleep(remaining / 1_000_000_000)
mark('ready')
while not gate.exists():
    if time.monotonic_ns() >= deadline:
        raise SystemExit('trace gate timeout')
    time.sleep(.01)
window = json.loads(gate.read_text())
sleep_to(window['start_ns'])
mark('trace-start')
sleep_to(window['end_ns'])
mark('trace-end')
"""


def require(condition, message):
    if not condition:
        raise ValueError(message)


def save(path, value):
    pending = path.with_suffix('.pending')
    pending.write_text(json.dumps(value, indent=2) + '\n')
    pending.replace(path)


def launch_guard(seconds):
    now = time.time()
    require(now < LAUNCH and now + seconds + STARTUP + FLUSH + 3 < OFF,
            'outside authorized launch window')


def guard(seconds):
    require(os.geteuid() == 0, 'root required')
    require((PROC / 'sys/kernel/random/boot_id').read_text().strip() == BOOT,
            'wrong server boot')
    require(os.sched_getaffinity(0) == {0}, 'run supervisor under taskset -c 0')
    launch_guard(seconds)


def canonical(path):
    require(path.is_relative_to(ROOT) and path.resolve(strict=True) == path,
            f'noncanonical reservation path: {path}')
    return path


def small_file(path):
    fd = os.open(canonical(path), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        require(stat.S_ISREG(os.fstat(fd).st_mode), f'not a regular file: {path}')
        content = stream.read(4097)
    require(len(content) <= 4096, f'file too large: {path}')
    return content


def inode(info):
    return dict(inode=info.st_ino, device=[os.major(info.st_dev), os.minor(info.st_dev)],
                size=info.st_size, mtime_ns=info.st_mtime_ns, ctime_ns=info.st_ctime_ns)


def file_record(path, digest):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        require(stat.S_ISREG(before.st_mode), f'not a regular file: {path}')
        sha = hashlib.file_digest(stream, 'sha256').hexdigest()
        require(sha == digest and inode(before) == inode(os.fstat(stream.fileno())),
                f'wrong file hash or file changed: {path}')
    return dict(path=str(path), sha256=sha, **inode(before))


def same_inode(record, info):
    return all(record[k] == v for k, v in inode(info).items())


def exe_link(proc):
    return os.readlink(proc / 'exe')


def executable(proc, path, sha):
    link = exe_link(proc)
    require(link == str(path), f'wrong executable path for {proc}: {link}')
    identity = file_record(proc / 'exe', sha)
    require(same_inode(identity, canonical(path).stat()) and exe_link(proc) == str(path),
            f'wrong executable inode for {proc}')
    return dict(identity, path=str(path))


def runtime_pin(proc):
    link = exe_link(proc)
    if link == str(ROOT / RUNTIME):
        return ROOT / RUNTIME, PINS[RUNTIME], None
    pin = json.loads(small_file(ROOT / 'followup/jfocus-pins.json'))
    require(isinstance(pin, dict) and set(pin) == {'path', 'sha256'}
            and isinstance(pin['path'], str) and pin['path'] == link
            and isinstance(pin['sha256'], str) and re.fullmatch('[0-9a-f]{64}', pin['sha256']),
            'runtime missing from foreground pin manifest')
    return canonical(Path(link)), pin['sha256'], pin


def proc_stat(proc):
    text = (proc / 'stat').read_text(errors='replace')
    pid, _, tail = text.partition(' (')
    comm, _, fields = tail.rpartition(') ')
    fields = fields.split()
    require(pid == proc.name and len(fields) >= 37, f'invalid proc stat: {proc}')
    return dict(tid=int(pid), comm=comm, state=fields[0], start_ticks=int(fields[19]),
                cpu=int(fields[36]), flags=int(fields[6]))


def live(proc, ticks):
    info = proc_stat(proc)
    require(info['start_ticks'] == ticks and info['state'] not in ('Z', 'X', 'x'),
            f'PID/TID drift or exit: {proc}')
    return info


def threads(proc):
    rows = []
    for task in sorted((proc / 'task').iterdir()):
        row = proc_stat(task)
        row['affinity'] = sorted(os.sched_getaffinity(row['tid']))
        live(task, row['start_ticks'])
        rows.append(row)
    require(rows and {r['tid'] for r in rows} == {int(p.name) for p in (proc / 'task').iterdir()},
            f'thread membership changed: {proc}')
    return rows


def argv_of(proc):
    return (proc / 'cmdline').read_bytes().rstrip(b'\0').decode().split('\0')


def foreground_argv(runtime, user, port):
    return [str(runtime), str(ROOT / 'directpath-qs.config'),
            f'--interpreter_path={ROOT}/baseline/install/bin/ld.so',
            f'--glibc_path={ROOT}/baseline/install/lib/',
            f'--ld_path={ROOT}/followup/deps/usr/lib/x86_64-linux-gnu',
            f'--uid={user.pw_uid}', f'--gid={user.pw_gid}', '--port=42', '--',
            str(ROOT / MEMCACHED), '-l', '10.10.1.1', '-p', port, '-U', '0',
            '-t', '1', '-m', '64', '-c', '256', '-B', 'ascii']


def stable(proc, ticks, identity):
    live(proc, ticks)
    require(exe_link(proc) == identity['path'] and same_inode(identity, (proc / 'exe').stat()),
            f'executable drift: {proc}')


def foreground(proc, ticks, folder, suffix):
    info = live(proc, ticks)
    status = (proc / 'status').read_text()
    require(re.search(rf'^Tgid:\s+{proc.name}$', status, re.MULTILINE),
            'LC PID is not a thread-group leader')
    runtime, digest, pin = runtime_pin(proc)
    identity = executable(proc, runtime, digest)
    argv = argv_of(proc)
    user = pwd.getpwnam('jahnke')
    require(len(argv) == 24 and re.fullmatch('[1-9][0-9]{4}', argv[13])
            and 42000 <= int(argv[13]) <= 47999
            and argv == foreground_argv(runtime, user, argv[13]), 'wrong LC Memcached argv')
    config = small_file(ROOT / 'directpath-qs.config').decode()
    expected = {'host_addr': ['10.10.1.1'], 'host_netmask': ['255.255.255.0'],
                'host_gateway': ['10.10.1.2'], 'runtime_kthreads': ['1'],
                'runtime_spinning_kthreads': ['0', '1'], 'runtime_guaranteed_kthreads': ['1'],
                'runtime_priority': ['lc'], 'runtime_quantum_us': ['0'],
                'enable_directpath': ['qs']}
    rows = [line.partition('#')[0].split() for line in config.splitlines()]
    for key, values in expected.items():
        matches = [row[1:] for row in rows if row and row[0] == key]
        require(len(matches) == 1 and matches[0] in [[v] for v in values],
                f'wrong foreground config: {key}')
    maps = (proc / 'maps').read_text(errors='replace')
    maps_path = folder / f'lc-{suffix}.maps'
    maps_path.write_text(maps)
    cache = file_record(canonical(ROOT / MEMCACHED), PINS[MEMCACHED])
    for elf in (identity, cache):
        dev = tuple(elf['device'])
        require(any('x' in perms and tuple(int(x, 16) for x in device.split(':')) == dev
                    and int(inode) == elf['inode']
                    for _, perms, _, device, inode, *_ in map(str.split, maps.splitlines())),
                f'pinned executable absent from LC maps: {elf["path"]}')
    members = threads(proc)
    app = [row for row in members if row['affinity'] == [4]]
    require(len(app) == 1, 'expected one LC CPU 4 kthread')
    stable(proc, ticks, identity)
    require(argv_of(proc) == argv, 'foreground argv changed during snapshot')
    return dict(tgid=info['tid'], process=info, argv=argv, exe=identity, memcached=cache,
                config=config, manifest_pin=pin, threads=members, cpu4_kthread=app[0],
                maps=maps_path.name, observed_ns=time.monotonic_ns())


def scheduler_mode(argv):
    require(argv[:2] == [str(ROOT / IOKERNEL), 'ias'], 'wrong IAS executable or policy')
    args = argv[1:]
    if args == IAS:
        return 'default'
    require(args.count('noidlefastwake') == 1, 'wrong IAS options')
    option = args.index('noidlefastwake')
    require(args[option - 1] not in ('numanode', 'nicpci')
            and args[:option] + args[option + 1:] == IAS, 'wrong IAS options')
    return 'noidlefastwake'


def scheduler(folder, suffix):
    path = folder / f'ipv4-{suffix}.json'
    cmd = ['/usr/sbin/ip', '-j', '-4', 'address', 'show']
    with path.open('x') as out, (folder / f'ipv4-{suffix}.stderr').open('x') as err:
        result = subprocess.run(cmd, env=ENV, stdout=out, stderr=err, timeout=3)
    require(result.returncode == 0, 'IPv4 phase inspection failed')
    addresses = json.loads(path.read_text())
    require(isinstance(addresses, list) and addresses
            and not any(a.get('local') in ('10.10.1.1', '10.10.1.3')
                        for dev in addresses for a in dev.get('addr_info', [])),
            'wrong Junction address phase')
    modules = [name for name in ('ksched', 'fake_idle') if (Path('/sys/module') / name).exists()]
    require('ksched' in modules, 'ksched is absent')
    candidates = []
    for proc in PROC.glob('[0-9]*'):
        try:
            link = Path(exe_link(proc).removesuffix(' (deleted)'))
        except (FileNotFoundError, ProcessLookupError):
            continue
        if link.name == 'iokerneld' and link.is_relative_to(ROOT):
            candidates.append(proc)
    require(len(candidates) == 1, 'expected one live reservation iokerneld')
    proc, = candidates
    info = proc_stat(proc)
    identity = executable(proc, ROOT / IOKERNEL, PINS[IOKERNEL])
    argv = argv_of(proc)
    mode = scheduler_mode(argv)
    members = threads(proc)
    require(len(members) >= 2 and any(r['tid'] == info['tid'] for r in members)
            and all(r['affinity'] == ([3] if r['tid'] == info['tid'] else [2]) for r in members),
            'wrong IAS thread placement')
    stable(proc, info['start_ticks'], identity)
    require(argv_of(proc) == argv, 'IAS argv changed during snapshot')
    return dict(tgid=info['tid'], process=info, exe=identity, argv=argv, mode=mode, threads=members,
                ipv4=path.name, ipv4_argv=cmd, modules=modules, observed_ns=time.monotonic_ns())


def check_live(lc, iok):
    for subject in (lc, iok):
        stable(PROC / str(subject['tgid']), subject['process']['start_ticks'], subject['exe'])
    thread = lc['cpu4_kthread']
    live(PROC / str(lc['tgid']) / 'task' / str(thread['tid']), thread['start_ticks'])
    require(os.sched_getaffinity(thread['tid']) == {4}, 'LC CPU 4 kthread affinity drift')


def bounded_tasks(proc, deadline):
    rows = []
    with os.scandir(proc / 'task') as entries:
        for entry in entries:
            if time.monotonic_ns() >= deadline or len(rows) >= 1024:
                return rows, True
            task = Path(entry.path)
            row = proc_stat(task)
            row['affinity'] = sorted(os.sched_getaffinity(row['tid']))
            live(task, row['start_ticks'])
            rows.append(row)
    return rows, False


def scan_cpu4(lc, cursor=None, limit=4096):
    """Retain the directory offset across polls so later PIDs receive coverage."""
    start = time.monotonic_ns()
    deadline = start + 50_000_000
    rows = []
    owned = cursor is None
    if owned:
        cursor = {}
    if 'entries' not in cursor:
        cursor['entries'] = os.scandir(PROC)
    visited = 0
    truncated = True
    try:
        while visited < limit and time.monotonic_ns() < deadline:
            entry = next(cursor['entries'], None)
            if entry is None:
                cursor.pop('entries').close()
                truncated = False
                break
            visited += 1
            if not entry.name.isdecimal() or int(entry.name) == lc['tgid']:
                continue
            proc = Path(entry.path)
            try:
                if os.sched_getaffinity(int(entry.name)) != {4}:
                    continue
                info = proc_stat(proc)
                kernel_thread = bool(info['flags'] & 0x00200000)
                link = None if kernel_thread else exe_link(proc)
                argv = argv_of(proc) if link == str(ROOT / RUNTIME) else []
                worker = len(argv) > 9 and argv[7:9] == ['--port=46', '--'] and (
                    argv[9] in {str(ROOT / w) for w in WORKERS})
                row = dict(info, exe=link, affinity=[4], kernel_thread=kernel_thread,
                           be_argv_candidate=worker)
                live(proc, info['start_ticks'])
                rows.append(row)
                if worker:
                    row.update(argv=argv, threads=[], threads_truncated=True)
                    row['threads'], row['threads_truncated'] = bounded_tasks(proc, deadline)
            except (OSError, ValueError):
                continue
    finally:
        if owned and 'entries' in cursor:
            cursor.pop('entries').close()
    return dict(observed_ns=start, finished_ns=time.monotonic_ns(), visited=visited,
                truncated=truncated, tasks=rows)


def record_argv(kind, folder, gate, ready_by):
    event = 'sched:sched_switch' if kind == 'switches' else 'cpu-clock:u'
    options = [] if kind == 'switches' else ['-F', '997', '--strict-freq', '--call-graph', 'fp']
    return [PERF, 'record', '--clockid', 'mono', '-a', '-C', '4', '-m', '256',
            '--no-buildid-cache', '-e', event, *options, '-o', str(folder / 'perf.data'),
            '--', '/usr/bin/python3', '-c', WORKLOAD, str(folder), str(gate), str(ready_by)]


def decode_argv(kind, folder):
    pc = kind == 'sample'
    fields = 'comm,pid,tid,cpu,time,event,' + ('ip,sym,dso' if pc else 'trace')
    # Decode the sampled IP itself. The FP stacks remain available in perf.data.
    return [PERF, 'script', '--ns', '--show-lost-events', *(['-G'] if pc else []),
            '-F', fields, '-i', str(folder / 'perf.data')]


def spawn(argv, folder, name, record):
    record.update(argv=argv, stdout=f'{name}.stdout', stderr=f'{name}.stderr',
                  spawned_ns=time.monotonic_ns())
    with (folder / record['stdout']).open('x') as out, (folder / record['stderr']).open('x') as err:
        child = subprocess.Popen(argv, env=ENV, cwd=folder, stdout=out, stderr=err,
                                 start_new_session=True)
    record['pid'] = child.pid
    return child


def exited(child):
    # Keep the leader unreaped until cleanup so the process group ID stays ours.
    return os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)


def group_signal(child, sig):
    try:
        os.killpg(child.pid, sig)
    except ProcessLookupError:
        pass


def finish(children, abort):
    # Signal all failed/incomplete groups before waiting for any one of them.
    failed = [(child, rec) for child, rec in children
              if abort or (status := exited(child)) is None
              or status.si_code != os.CLD_EXITED or status.si_status != 0]
    for child, rec in failed:
        rec['cleanup'] = 'TERM/KILL'
        group_signal(child, signal.SIGTERM)
    if failed:
        time.sleep(0.25)
        for child, _ in failed:
            group_signal(child, signal.SIGKILL)
    for child, rec in children:
        try:
            rec['exit'] = child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            rec['exit'] = None
            rec['wait_error'] = 'owned leader still present after SIGKILL'
        rec['reaped_ns'] = time.monotonic_ns()


def marker(folder, name):
    value = json.loads((folder / f'{name}.json').read_text())
    require(type(value['monotonic_ns']) is int and type(value['pid']) is int and value['pid'] > 0,
            f'invalid {name} marker')
    return value


def validate_markers(marks, record, window):
    ready, start, end = (marks[k] for k in ('ready', 'trace-start', 'trace-end'))
    r, s, e = (m['monotonic_ns'] for m in (ready, start, end))
    require(ready['pid'] == start['pid'] == end['pid'] and
            record['spawned_ns'] <= r <= window['start_ns'] <= s < window['end_ns']
            <= e <= record['reaped_ns'], 'markers do not bracket the common monotonic window')


def measure(folder, seconds, mode, receipt, interrupted):
    children = []
    ready_by = time.monotonic_ns() + STARTUP * NS
    kinds = ('switches', 'sample') if mode == 'sample' else ('switches',)
    gate = folder / 'window.json'
    records = receipt['records']
    abort = True
    cursor = {}
    try:
        for kind in kinds:
            require(not interrupted(), 'trace interrupted')
            launch_guard(seconds)
            stream = folder / kind
            stream.mkdir()
            records[kind] = dict(markers={})
            rec = records[kind]['record'] = {}
            children.append((spawn(record_argv(kind, stream, gate, ready_by), stream, 'record', rec),
                             rec))
        with (folder / 'cpu4-affinity.jsonl').open('x') as scan:
            window = None
            scan_at = 0
            while True:
                now = time.monotonic_ns()
                require(not interrupted(), 'trace interrupted')
                require(time.time() < OFF - 3, 'hard cutoff approaching')
                if window is None:
                    require(now < ready_by, 'perf workload readiness timeout')
                else:
                    require(now < window['end_ns'] + FLUSH * NS, 'perf record TTL expired')
                complete = True
                for (kind, (child, _)) in zip(kinds, children):
                    stream = folder / kind
                    marks = records[kind]['markers']
                    status = exited(child)
                    for name in ('ready', 'trace-start', 'trace-end'):
                        if name not in marks and (stream / f'{name}.json').exists():
                            marks[name] = marker(stream, name)
                    if status is None:
                        complete = False
                    else:
                        require(window is not None and 'trace-end' in marks
                                and status.si_code == os.CLD_EXITED and status.si_status == 0,
                                f'{kind} perf exited early or failed')
                if complete:
                    break
                if window is None and all('ready' in records[k]['markers'] for k in kinds):
                    launch_guard(seconds)
                    start = time.monotonic_ns() + LEAD_NS
                    window = receipt['window'] = dict(start_ns=start, end_ns=start + seconds * NS)
                    save(gate, window)
                if now >= scan_at:
                    check_live(receipt['lc_start'], receipt['ias_start'])
                    scan.write(json.dumps(scan_cpu4(receipt['lc_start'], cursor)) + '\n')
                    scan.flush()
                    scan_at = now + NS // 2
                time.sleep(.02)
        abort = False
    finally:
        if 'entries' in cursor:
            cursor['entries'].close()
        finish(children, abort)
    for kind in kinds:
        rec = records[kind]
        require(rec['record']['exit'] == 0, f'{kind} perf record failed')
        validate_markers(rec['markers'], rec['record'], receipt['window'])
        require((folder / kind / 'perf.data').stat().st_size > 0, f'{kind} perf.data empty')


HEADER = re.compile(r'^\s*.+?\s+(-1|\d+)[/ ]+\s*(-1|\d+)\s+\[(\d+)\]\s+'
                    r'(\d+)\.(\d{9}):\s+(\S+):\s*(.*)$')
SWITCH = re.compile(r'\bprev_pid=(\d+)\s+.*==>\s+.*\bnext_pid=(\d+)\b')
COMPACT = re.compile(r'^.*?:(\d+)\s+\[-?\d+\]\s+\S+\s+==>\s+.*?:(\d+)\s+\[-?\d+\]\s*$')
PC = re.compile(r'((?:0x)?[0-9a-fA-F]+)\s+(.*?)\s*\((.+)\)\s*$')
LOSS = re.compile(r'PERF_RECORD_LOST|\blost\s+(?:\d+\s+(?:events|samples|chunks)|events|samples)'
                  r'|\bdropped\s+\d+\s+(?:events|samples)|failed to keep up', re.IGNORECASE)


def summarize(kind, lines, window, bounds, lc_tid, deadline):
    summary = dict(before=0, inside=0, after=0)
    tids = set()
    unknown_symbol = unknown_dso = lc_samples = lc_unknown_symbol = 0
    last = bounds[0]
    previous_next = None
    after_unattributed = False
    for line in lines:
        require(time.monotonic_ns() < deadline, 'decode inspection TTL expired')
        require(not LOSS.search(line), 'perf reported lost events or samples')
        if not line.strip():
            continue
        m = HEADER.fullmatch(line.rstrip('\n'))
        require(m is not None, 'unexpected perf script row')
        pid, tid, cpu, sec, ns, event, detail = m.groups()
        unattributed = '-1' in (pid, tid)
        if unattributed:
            # perf can lose the comm attribution for an exiting kernel task.
            # The switch tracepoint still records the outgoing and incoming TIDs.
            require(kind == 'switches' and pid == tid == '-1'
                    and line[:m.start(1)].strip() == ':-1'
                    and re.fullmatch(r'kworker/dying:[1-9]\d* \[\d+\] X ==> swapper/4:0 \[\d+\]', detail),
                    'unattributed perf event')
        stamp = int(sec) * NS + int(ns)
        require(int(cpu) == 4 and last <= stamp <= bounds[1], 'wrong perf CPU or clock')
        last = stamp
        where = ('before' if stamp < window['start_ns'] else
                 'inside' if stamp < window['end_ns'] else 'after')
        summary[where] += 1
        if kind == 'switches':
            switch = SWITCH.search(detail) or COMPACT.fullmatch(detail)
            require(event == 'sched:sched_switch' and switch is not None, 'wrong switch event')
            prev, following = map(int, switch.groups())
            if unattributed or after_unattributed:
                require(previous_next == prev, 'unattributed switch ownership discontinuity')
            if unattributed:
                require(prev != lc_tid, 'exiting kernel task collides with live foreground')
            previous_next = following
            after_unattributed = unattributed
            tids.update((prev, following))
        else:
            pc = PC.fullmatch(detail)
            require(event in ('cpu-clock:u', 'cpu-clock') and pc is not None, 'wrong PC event')
            tids.add(int(tid))
            if where == 'inside':
                ip, sym, dso = pc.groups()
                sym = sym.strip()
                absent = (int(ip, 16) == 0 or sym in ('', '[unknown]', 'unknown', '??')
                          or sym == ip or bool(re.fullmatch(r'0x[0-9a-fA-F]+', sym)))
                unknown_symbol += absent
                unknown_dso += dso in ('[unknown]', 'unknown', '??')
                if int(tid) == lc_tid:
                    lc_samples += 1
                    lc_unknown_symbol += absent
    summary['observed_tids'] = sorted(tids)
    if kind == 'sample':
        summary.update(missing_symbol=unknown_symbol, missing_dso=unknown_dso,
                       lc_samples=lc_samples, lc_missing_symbol=lc_unknown_symbol)
    return summary


def decode(folder, kind, rec, window, lc_tid, interrupted):
    entry = rec['decode'] = {}
    child = spawn(decode_argv(kind, folder), folder, 'decode', entry)
    until = time.monotonic_ns() + int(min(DECODE, OFF - 3 - time.time()) * NS)
    abort = True
    cursor = {}
    try:
        while exited(child) is None:
            require(time.monotonic_ns() < until and time.time() < OFF - 3
                    and not interrupted(), 'perf decode TTL/cutoff/interruption')
            time.sleep(.03)
        abort = False
    finally:
        finish([(child, entry)], abort)
    require(entry['exit'] == 0, f'{kind} perf script failed')
    for name in ('record.stdout', 'record.stderr', 'decode.stderr'):
        with (folder / name).open(errors='replace') as lines:
            for line in lines:
                require(not LOSS.search(line), f'perf loss indication in {kind}/{name}')
    capture = rec['record']
    with (folder / entry['stdout']).open(errors='replace') as lines:
        rec['counts'] = summarize(kind, lines, window, (capture['spawned_ns'], capture['reaped_ns']),
                                  lc_tid, until)
    rec['loss_indications'] = 0


def compare_epochs(receipt):
    a, b = receipt['lc_start'], receipt['lc_end']
    for key in ('tgid', 'argv', 'exe', 'memcached', 'config', 'manifest_pin'):
        require(a[key] == b[key], f'LC {key} drift')
    require(a['cpu4_kthread']['tid'] == b['cpu4_kthread']['tid']
            and a['cpu4_kthread']['start_ticks'] == b['cpu4_kthread']['start_ticks'],
            'LC CPU 4 kthread drift')
    birth = {row['tid']: row['start_ticks'] for row in a['threads']}
    require(all(birth.get(r['tid'], r['start_ticks']) == r['start_ticks'] for r in b['threads']),
            'LC TID reused between snapshots')
    a, b = receipt['ias_start'], receipt['ias_end']
    for key in ('tgid', 'argv', 'exe'):
        require(a[key] == b[key], f'IAS {key} drift')
    require(a['process']['start_ticks'] == b['process']['start_ticks'], 'IAS PID drift')


def collect(folder, pid, ticks, seconds, mode, interrupted):
    receipt = dict(id=folder.name, boot=BOOT, tgid=pid, start_ticks=ticks, seconds=seconds,
                   mode=mode, cpu=4, supervisor_affinity=[0], clock='CLOCK_MONOTONIC',
                   wall_ns=time.time_ns(), monotonic_ns=time.monotonic_ns(), records={},
                   purpose='diagnostic', ok=False)
    errors = receipt['errors'] = []

    def attempt(name, action, *args):
        try:
            return action(*args)
        except Exception as exc:
            errors.append(f'{name}: {exc}')
            return None

    proc = PROC / str(pid)
    save(folder / 'receipt.json', receipt)
    try:
        receipt['ias_start'] = scheduler(folder, 'start')
        receipt['lc_start'] = foreground(proc, ticks, folder, 'start')
        attempt('record', measure, folder, seconds, mode, receipt, interrupted)
        receipt['lc_end'] = attempt('lc_end', foreground, proc, ticks, folder, 'end')
        receipt['ias_end'] = attempt('ias_end', scheduler, folder, 'end')
        if receipt['lc_end'] and receipt['ias_end']:
            attempt('identity', compare_epochs, receipt)
        if 'window' in receipt:
            for kind, rec in receipt['records'].items():
                if rec['record'].get('exit') != 0 or interrupted() or time.time() >= OFF - 3:
                    continue
                attempt(f'{kind} decode', decode, folder / kind, kind, rec, receipt['window'],
                        receipt['lc_start']['cpu4_kthread']['tid'], interrupted)
        if interrupted():
            errors.append('trace interrupted')
        if any('counts' not in rec for rec in receipt['records'].values()) and not errors:
            errors.append('missing decoded event evidence')
    except Exception as exc:
        errors.append(str(exc))
    finally:
        receipt.update(ok=not errors, finished_wall_ns=time.time_ns(),
                       finished_monotonic_ns=time.monotonic_ns())
        save(folder / 'receipt.json', receipt)
    require(receipt['ok'], '; '.join(errors))


def run(run_id, pid, ticks, seconds, mode):
    guard(seconds)
    root = ROOT / 'followup/jtrace'
    canonical(root.parent)
    root.mkdir(mode=0o755, exist_ok=True)
    canonical(root)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        require(info.st_uid == 0 and not (info.st_mode & 0o022), 'unsafe trace directory')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        folder = root / run_id
        folder.mkdir(mode=0o755)
        stopped = False

        def stop(*_):
            nonlocal stopped
            stopped = True

        old = {sig: signal.signal(sig, stop) for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)}
        try:
            collect(folder, pid, ticks, seconds, mode, lambda: stopped)
        finally:
            for sig, handler in old.items():
                signal.signal(sig, handler)
    finally:
        os.close(fd)


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('id')
    parser.add_argument('lc_pid', type=int)
    parser.add_argument('lc_start_ticks', type=int)
    parser.add_argument('seconds', type=int)
    parser.add_argument('mode', choices=('switches', 'sample'))
    args = parser.parse_args(argv)
    if not (re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]{0,75}', args.id)
            and args.lc_pid > 1 and args.lc_start_ticks > 0 and 20 <= args.seconds <= 85):
        parser.error('invalid capture ID, foreground PID/start ticks, or duration (20..85 seconds)')
    return args


if __name__ == '__main__':
    a = arguments()
    try:
        run(a.id, a.lc_pid, a.lc_start_ticks, a.seconds, a.mode)
    except (OSError, ValueError) as exc:
        raise SystemExit(f'core_trace: {exc}') from exc

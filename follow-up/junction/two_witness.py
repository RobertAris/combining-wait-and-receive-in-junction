"""Acquire or replay the optional CPU-2 witness for a held two-core mode.

The launch machine needs the original two-core artifacts and deployed profiles.
Replay reads captured evidence and leaves the held result untouched.
"""
import argparse
from bisect import bisect_left
import csv
import hashlib
import json
import math
import re
from subprocess import SubprocessError
import sys
from dataclasses import dataclass
from pathlib import Path
import tarfile
from types import SimpleNamespace

from native_control import BOOT, ELF, ROOT, STOCK, SUPERVISOR, ZLIB

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'ias'))
from guest_worker import CSV_HEADER, HOST_SHA, LOG_LIMIT, SUMMARY, launch_spec, parse_work

NATIVE_SHA = 'da40ab08f958f31032bf994fdbf3a03c5a3be5a2d27030091668cf7778159afc'
MODES = ('twocore', 'stockmask')
NS = 1_000_000_000
SECONDS = 8
RATE = 4000
SERVICE_SECONDS = 24
SEEDS = (79701, 79702, 79703)
LAUNCH_NS = 1796300100 * NS
STOP_NS = 1796301000 * NS
IMAGE = str(ROOT / 'followup/verified_compress_stream')
RUNTIME_RELATIVE = 'baseline/build/junction/junction_run'
RUNTIME = str(ROOT / RUNTIME_RELATIVE)
# worker_capture bounds empty-procfs exit confirmation on the server clock.
EMPTY_PROC_WAIT_NS = 250_000_000
# Linux x86-64 /proc stat expresses user and system time in USER_HZ ticks.
GUEST_USER_HZ = 100
GUEST_CPU_QUANTIZATION_NS = 2 * NS // GUEST_USER_HZ
RUN_ID = r'jf-wit-(twocore|stockmask)-b[1-3]-(host|co)'
DIGEST = re.compile(r'[0-9a-f]{64}')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def file_sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def unique_object(pairs):
    result = dict(pairs)
    require(len(pairs) == len(result), 'duplicate JSON key')
    return result


def read_json(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique_object)


def save_json(path, value):
    with path.open('x') as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write('\n')


def archive_files(path, limits):
    """Read only required regular members, with one occurrence of each."""
    result = {}
    with tarfile.open(path, 'r:gz') as archive:
        for member in archive:
            name = member.name.removeprefix('./')
            if name in limits:
                require(name not in result and member.isfile() and 0 < member.size <= limits[name],
                        f'invalid archive member {name}')
                with archive.extractfile(member) as stream:
                    result[name] = stream.read()
    require(result.keys() == limits.keys(), f'missing archive members {limits.keys() - result.keys()}')
    return result


@dataclass(frozen=True)
class Work:
    start: int
    end: int
    ready: int
    last_live: int
    rows: tuple
    samples: tuple
    same_clock: bool

    @property
    def units(self):
        return self.rows[-1][2]

    @property
    def mib_s(self):
        return self.units * NS / (16 * (self.end - self.start))

    def bounds(self):
        if self.same_clock:
            return [(row[0], row[0]) for row in self.rows]
        # A single thread cannot accrue more CPU time than wall time. Its CPU
        # prefix places a sample after launch and its CPU suffix before exit.
        # Widen by 1 ms for accounting uncertainty. Guest elapsed stamps
        # validate workload duration and never need a host clock mapping.
        first, last = self.rows[0][1], self.rows[-1][1]
        def minimum(cpu_ns):
            return max(0, cpu_ns - 1_000_000)
        return [(self.start + minimum(row[1] - first), self.end - minimum(last - row[1]))
                for row in self.rows]


def check_native_cpu(work):
    # Each schedstat read is bracketed by the preceding post-read stamp (or
    # launch) and its own post-read stamp. Between a read and a CSV stamp a
    # single-thread process can accrue at most that much wall time in CPU.
    seen, cpu = zip(*work.samples)
    earliest = (work.start, *seen[:-1])
    offsets = []
    for stamp, thread_cpu, *_ in work.rows:
        index = bisect_left(seen, stamp)
        before = max(0, index - 1)
        after = min(len(seen) - 1, index + 1)
        lower = cpu[before] - max(0, seen[before] - stamp)
        upper = cpu[after] + max(0, stamp - earliest[after])
        offsets.append((lower - thread_cpu, upper - thread_cpu))
    # An unknown initial offset cancels in deltas. All rows must admit one
    # offset, with 10 ms of counter skew allowed across interval endpoints.
    lower, upper = zip(*offsets)
    require(max(lower) <= min(upper) + 10_000_000,
            'native schedstat and CSV thread CPU disagree')


def check_guest_cpu(work):
    # The final worker stat read in each live sample falls between the
    # preceding sample's post-read stamp and this sample's post-read stamp.
    # Across any two reads the deltas in utime and stime can each overstate
    # elapsed CPU by one tick. Keep the tightest constraint from a prior read.
    lower_read_ns = work.start
    prior_limit = math.inf
    for upper_read_ns, cpu_ns in work.samples:
        require(cpu_ns - upper_read_ns <= prior_limit + GUEST_CPU_QUANTIZATION_NS,
                'guest process CPU time exceeds the CPU-4 read brackets')
        prior_limit = min(prior_limit, cpu_ns - lower_read_ns)
        lower_read_ns = upper_read_ns


def validate_work(rec, data, log, *, guest, samples):
    start_key, end_key = ('launch_host_ns', 'exit_host_ns') if guest else ('host_start_ns', 'host_end_ns')
    ready_key, live_key = (('first_verified_ready_host_ns', 'last_live_host_ns') if guest
                           else ('first_verified_ns', 'last_verified_ns'))
    start, end = rec[start_key], rec[end_key]
    require(type(start) is int and type(end) is int and 0 < start < end and
            SECONDS * NS <= end - start <= (15 if guest else 13) * NS and
            rec['seconds'] == SECONDS and rec.get('work_error') is None,
            'worker launch, exit or duration')
    csv_end = end
    if guest:
        require(rec.get('exit_observation') in ('waitid', 'proc_stat'), 'unconfirmed guest exit')
        if 'empty_proc_read' in rec:
            empty_read = rec['empty_proc_read']
            csv_end = empty_read['host_ns']
            require(empty_read['field'] in ('cmdline', 'maps') and type(csv_end) is int and
                    start <= rec[ready_key] <= rec[live_key] < csv_end <= end and
                    end - csv_end < EMPTY_PROC_WAIT_NS,
                    'guest empty procfs read ordering or exit confirmation bound')
    span = rec['host_span_ns']
    require(type(span) is int and span == csv_end - start, 'worker CSV validation span')
    data_sha = sha(data)
    require(rec['output'] == {'sha256': data_sha, 'size': len(data)} and
            rec['guest_log'] == {'sha256': sha(log), 'size': len(log)},
            'worker CSV or log hash/size')
    lines = log.splitlines(keepends=True)
    headers = [i for i, line in enumerate(lines) if line.startswith(CSV_HEADER.encode())]
    require(len(headers) == 1, 'missing or duplicate compressor CSV header in stdout')
    csv_lines = data.splitlines(keepends=True)
    i = headers[0]
    end_csv = i + len(csv_lines)
    summary = [(j, SUMMARY.fullmatch(line.rstrip(b'\n'))) for j, line in enumerate(lines)
               if b'verified_compress version' in line]
    metrics = parse_work(data, SECONDS, span)
    extra_rows = any(re.match(rb'\s*[+-]?\d+(?:\s*,|\s*$)', line) or
                     re.search(rb',[+-]?\d+,[+-]?\d+(?:,|\r?$)', line)
                     for line in lines[:i] + lines[end_csv:])
    require(lines[i:end_csv] == csv_lines and not extra_rows and len(summary) == 1 and
            summary[0][0] >= end_csv and summary[0][1] is not None and
            summary[0][1].groups() == (b'1.3', str(metrics['units']).encode()) and
            rec['work'] == dict(metrics, zlib_version='1.3'),
            'compressor stdout/summary or work units')
    rows = tuple(tuple(map(int, line.split(b','))) for line in csv_lines[1:])
    require(all(0 < b[1] - a[1] <= b[0] - a[0] + 1_000_000 for a, b in zip(rows, rows[1:])),
            'compressor thread CPU progression')
    stamps = [s[0] for s in samples]
    cpu = [s[1] for s in samples]
    require(len(samples) >= 50 and start <= rec[ready_key] == stamps[0] <
            stamps[-1] == rec[live_key] <= end and
            all(0 < b - a <= NS // 4 for a, b in zip(stamps, stamps[1:])) and
            all(0 <= a <= b for a, b in zip(cpu, cpu[1:])) and cpu[-1] > cpu[0],
            'worker live clock, sampling gaps or CPU counters')
    work = Work(start, end, stamps[0], stamps[-1], rows, tuple(samples), not guest)
    require(all(start <= left <= right <= end for left, right in work.bounds()),
            'compressor production clock outside process lifetime')
    if guest:
        check_guest_cpu(work)
    else:
        check_native_cpu(work)
    return work


def progress(work, start, end):
    """Lower bounds on production and CPU inside one server-clock interval."""
    covered = [row for row, (left, right) in zip(work.rows, work.bounds(), strict=True)
               if start <= left <= right <= end]
    samples = [(t, cpu_ns) for t, cpu_ns in work.samples if start <= t <= end]
    require(len(covered) >= 2 and len(samples) >= 3, 'missing in-window work or CPU samples')
    first, last = covered[0], covered[-1]
    units, cpu_ns = last[2] - first[2], last[1] - first[1]
    # The sampling timestamp follows the procfs read. Its predecessor's
    # timestamp is a causal lower bound on when the next read occurred.
    # Discount guest tick quantization when reporting a lower bound.
    live_cpu_ns = samples[-1][1] - samples[1][1]
    if not work.same_clock:
        live_cpu_ns -= GUEST_CPU_QUANTIZATION_NS
    require(units > 0 and cpu_ns > 0 and live_cpu_ns > 0,
            'no sustained verified bytes and CPU progress')
    return dict(units=units, verified_bytes=65536 * units, thread_cpu_ns=cpu_ns,
                observed_cpu_ns=live_cpu_ns, production_rows=len(covered))


def joint_progress(guest, host, cache_window):
    cstart, cend = cache_window
    require(all(cstart < work.start < work.end < cend for work in (guest, host)),
            'worker envelope outside validated cache service')
    first = max(guest.ready, host.ready, guest.bounds()[0][1], host.bounds()[0][1])
    last = min(guest.last_live, host.last_live, guest.bounds()[-1][0], host.bounds()[-1][0])
    # Demand positive, byte-verified work and CPU advancement in both halves
    # of the inner shared interval, with at least half of the 8 s job covered.
    require(last - first >= (SECONDS // 2) * NS, 'insufficient simultaneous production window')
    cuts = [first, (first + last)//2, last]
    parts = [dict(server_ns=[a, b], guest=progress(guest, a, b), host=progress(host, a, b))
             for a, b in zip(cuts, cuts[1:])]
    for part in parts:
        a,b=part['server_ns']
        # Each conservative CPU delta is credited strictly inside the half.
        # Inclusion–exclusion bounds the time for which both threads ran.
        total=sum(part[role]['observed_cpu_ns'] for role in ('host','guest'))
        part['simultaneous_cpu_lower_ns']=max(0,total-(b-a))
        require(part['simultaneous_cpu_lower_ns']>0,'no positive simultaneous CPU lower bound')
    return dict(first_verified_ns=first, last_verified_ns=last, halves=parts)


# Runs only in the generated server-side derivative. The live snapshot is
# independent of the starter's pre-exec proof, which replay also checks.
HOST_PROOF = r'''
def process_cgroup(proc):
    unified = [line[3:] for line in (proc/'cgroup').read_text().splitlines()
               if line.startswith('0::/')]
    if len(unified) != 1 or '..' in Path(unified[0]).parts:
        raise ValueError('missing unambiguous unified cgroup')
    root = Path('/sys/fs/cgroup')
    directory = root / unified[0].lstrip('/')
    info = directory.stat()
    controller = directory
    while controller != root and not (controller/'cpuset.cpus.effective').exists():
        controller = controller.parent
    configured = controller/'cpuset.cpus'
    controller_path = '/' if controller == root else '/'+str(controller.relative_to(root))
    return dict(path=unified[0], inode=info.st_ino, controller_path=controller_path,
                configured=configured.read_text().strip() if configured.exists() else '',
                effective=(controller/'cpuset.cpus.effective').read_text().strip())


def scheduler_proof(g, h, pid, ticks):
    sp = Path('/proc')/str(pid)
    cgroup = process_cgroup(sp)
    exe = h.check_exe(sp, Path(SCHED_ARGV[0]), SCHED_DIGEST, workspace=ROOT)
    argv = (sp/'cmdline').read_bytes()
    if argv != os.fsencode('\0'.join(SCHED_ARGV)+'\0'):
        raise ValueError('scheduler actual argv')
    tasks = {}
    for task in (sp/'task').iterdir():
        tid = int(task.name)
        info = g.proc_stat(h, task)
        tasks[task.name] = dict(cpus=sorted(os.sched_getaffinity(tid)), cpu=info['cpu'],
                               ticks=info['start_ticks'], policy=os.sched_getscheduler(tid),
                               cgroup=(task/'cgroup').read_text().strip())
    if (g.proc_stat(h, sp)['start_ticks'] != ticks or set(tasks) != {t.name for t in (sp/'task').iterdir()}
            or len(tasks) < 2 or tasks[str(pid)]['cpus'] != [3]
            or process_cgroup(sp) != cgroup
            or cgroup['path'] != cgroup['controller_path']
            or cgroup['configured'] not in ('3-4', '3,4')
            or cgroup['effective'] not in ('3-4', '3,4')):
        raise ValueError('scheduler identity, cgroup or poller affinity')
    for item in tasks.values():
        if (item['cgroup'] != '0::'+cgroup['path'] or item['policy'] != 0
                or item['cpus'] not in ([3], [4], [3, 4]) or item['cpu'] not in (3, 4)
                or (MODE == 'twocore' and item['cpus'] != [3])):
            raise ValueError('scheduler thread escaped expected placement')
    siblings = {str(cpu): Path(f'/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list')
                .read_text().strip() for cpu in (2, 3, 4)}
    unit = Path(cgroup['path']).name
    if not re.fullmatch(r'[a-zA-Z0-9_.@-]+[.]service', unit):
        raise ValueError('scheduler must be in its own systemd service')
    observed = subprocess.check_output(['/usr/bin/systemctl', 'show', '--no-pager',
        '-p', 'MainPID', '-p', 'ControlGroup', '-p', 'AllowedCPUs', '-p', 'InvocationID',
        '-p', 'ExecMainStartTimestampMonotonic', '--', unit], text=True, timeout=3)
    systemd = dict(line.split('=', 1) for line in observed.splitlines())
    return dict(pid=pid, ticks=ticks, argv=SCHED_ARGV, cmdline_sha256=hashlib.sha256(argv).hexdigest(),
                cgroup=cgroup, exe=exe, tasks=tasks, siblings=siblings, boot=BOOT, systemd=systemd)


def worker_sample(g, h, pp, proc, info, policy, user, scheduler):
    fields = dict(line.split(':', 1) for line in (pp/'status').read_text().splitlines() if ':' in line)
    uids = list(map(int, fields['Uid'].split()))
    gids = list(map(int, fields['Gid'].split()))
    caps = {key: int(fields[key], 16) for key in ('CapInh', 'CapPrm', 'CapEff', 'CapAmb')}
    tasks = [int(p.name) for p in (pp/'task').iterdir()]
    mask = sorted(os.sched_getaffinity(proc.pid))
    cgroup = process_cgroup(pp)
    sp = Path('/proc')/str(scheduler['pid'])
    if (user.pw_uid <= 0 or user.pw_gid <= 0 or uids != [user.pw_uid]*4 or gids != [user.pw_gid]*4
            or any(caps.values()) or fields['Groups'].split() or user.pw_uid == 0 or tasks != [proc.pid]
            or mask != [2] or g.proc_stat(h, pp)['start_ticks'] != info['start_ticks']
            or process_cgroup(sp) != scheduler['cgroup']
            or g.proc_stat(h, sp)['start_ticks'] != scheduler['ticks']
            or cgroup['path'] == scheduler['cgroup']['path']
            or cgroup['path'].startswith(scheduler['cgroup']['path']+'/')):
        raise ValueError('independent unprivileged CPU-2 process or hard scheduler mask changed')
    schedstat = (pp/'schedstat').read_text().strip()
    return dict(host_ns=time.monotonic_ns(), cpu=info['cpu'], policy=policy, pid=proc.pid,
                ticks=info['start_ticks'], schedstat=schedstat,
                affinity=mask, tasks=tasks, uid=uids, gid=gids, groups=[], caps=caps,
                cgroup=cgroup, scheduler_cgroup=scheduler['cgroup'])


def cache_process(g, h, pid):
    if pid is None:
        return None
    proc = Path('/proc')/str(pid)
    info = g.proc_stat(h, proc)
    affinity = sorted(os.sched_getaffinity(pid))
    if affinity != [4] or info['cpu'] != 4 or info['state'] in ('X', 'Z'):
        raise ValueError('foreground runtime escaped CPU 4')
    return dict(pid=pid, ticks=info['start_ticks'], affinity=affinity)
'''


def substitute(source, anchor, replacement):
    require(source.count(anchor) == 1, f'native derivative anchor drift at {anchor.splitlines()[0]}')
    return source.replace(anchor, replacement, 1)


def cmdline_sha(argv):
    return sha(('\0'.join(argv) + '\0').encode('utf-8'))


def validate_profile(mode, profile):
    argv = profile['argv']
    digest = profile['digest']
    require(mode in MODES and profile['mode'] == mode and type(digest) is str and DIGEST.fullmatch(digest) and
            profile['relative'] == f'followup/shared-control/{digest}/iokerneld' and
            profile['effective_cpus'] == [3, 4] and profile['app_cpus'] == [4] and
            profile['base_mode'] == 'hw50' and profile['base_wake'] == 'hw' and profile['be_delay'] == 1 and
            (digest == STOCK) == (mode == 'stockmask'),
            'hardmask profile, topology or scheduler digest')
    require(argv == [str(ROOT / profile['relative']), 'ias', 'nobw', 'noht', 'noidlefastwake',
                     'numanode', '-1', '3,4' if mode == 'twocore' else '2,3,4',
                     'nicpci', '0000:41:00.0'], 'hardmask scheduler argv')
    return profile


def native_derivative(original, mode, profile):
    require(sha(original) == NATIVE_SHA, 'native_control.py source SHA-256 mismatch')
    validate_profile(mode, profile)
    source = original.decode('utf-8')
    source = substitute(source, '"""Verify a native SCHED_IDLE compressor on the stock Junction control CPU."""',
                        '"""Verify the independent SCHED_OTHER CPU-2 witness."""')
    source = substitute(source, 'def main():', f'MODE={mode!r}\nSCHED_ARGV={profile["argv"]!r}\n'
                        f'SCHED_DIGEST={profile["digest"]!r}\n' + HOST_PROOF + '\n\ndef main():')
    source = substitute(source, '    a=p.parse_args();clock_ok()',
                        """    p.add_argument('--cache-pid',type=int)
    a=p.parse_args();clock_ok()
    if a.name.endswith('-co') != (a.cache_pid is not None):raise ValueError('native foreground scope')""")
    source = substitute(source, "not re.fullmatch(r'jf-host2-b[1-5]-(ded|co)',a.name)",
                        "not re.fullmatch(r'jf-wit-'+MODE+r'-b[1-3]-(host|co)',a.name)")
    source = substitute(source, "raise ValueError('stock native control host or trial')",
                        "raise ValueError('native witness host or trial')")
    anchor = source.index('    def scheduler():')
    stop = source.index("    folder=BASE/'native-control'/a.name", anchor)
    source = substitute(source, source[anchor:stop], '''    def scheduler():
        return scheduler_proof(g,h,a.scheduler,a.ticks)
    if sha(image)!=ELF or user.pw_uid<=0 or user.pw_gid<=0:raise ValueError('witness worker pin or account')
''')
    source = substitute(source, "    h=g.load_host(script);primary=json.loads((BASE/'software.json').read_text())",
                        "    h=g.load_host(script)")
    source = substitute(source, "BASE/'native-control'/a.name", "BASE/'two-witness'/a.name")
    source = substitute(source, 'seconds=8,phase=phase,scheduler=scheduler(),worker_sha256',
                        'seconds=8,mode=MODE,supervisor_sha256=sha(Path(__file__)),scheduler=scheduler(),'
                        'cache=cache_process(g,h,a.cache_pid),worker_sha256')
    source = substitute(source, 'os.sched_setaffinity(0,{2});os.sched_setscheduler(0,os.SCHED_IDLE,os.sched_param(0))',
                        'os.sched_setaffinity(0,{2});os.sched_setscheduler(0,os.SCHED_OTHER,os.sched_param(0))')
    source = substitute(source, "clock_ok();rec['host_start_ns']=time.monotonic_ns()",
                        "clock_ok();rec['start_wall_ns']=time.time_ns();rec['host_start_ns']=time.monotonic_ns()")
    source = substitute(source, 'policy!=os.SCHED_IDLE', 'policy!=os.SCHED_OTHER')
    source = substitute(source, "rec['samples'].append(dict(host_ns=time.monotonic_ns(),cpu=2,policy=policy,"
                        "pid=proc.pid,schedstat=(pp/'schedstat').read_text().strip()))",
                        "rec['samples'].append(worker_sample(g,h,pp,proc,stat,policy,user,rec['scheduler']))")
    source = substitute(source, "rec['host_end_ns']=time.monotonic_ns();rec['exit']=proc.returncode",
                        "rec['host_end_ns']=time.monotonic_ns();rec['end_wall_ns']=time.time_ns();rec['exit']=proc.returncode")
    source = substitute(source, "rec['after_scheduler']=scheduler();rec['ok']=True",
                        "rec['after_scheduler']=scheduler();rec['after_cache']=cache_process(g,h,a.cache_pid);rec['ok']=True")
    compile(source, 'native witness derivative', 'exec')
    return source.encode()


def positive_int(value):
    return type(value) is int and value > 0


def cpu_list(value):
    cpus = set()
    for item in value.split(',') if value else ():
        a, sep, b = item.partition('-')
        require(a.isdecimal() and (not sep or b.isdecimal()), 'malformed Linux CPU list')
        first, last = int(a), int(b or a)
        require(0 <= first <= last < 4096 and not cpus.intersection(range(first, last + 1)),
                'noncanonical Linux CPU list')
        cpus.update(range(first, last + 1))
    return cpus


def check_cgroup(record):
    path = record['path']
    controller = record['controller_path']
    require(path.startswith('/') and '..' not in Path(path).parts and
            str(Path(path)) == path and positive_int(record['inode']) and str(Path(controller)) == controller and
            (controller == '/' or controller == path or path.startswith(controller+'/')),
            'invalid unified cgroup identity')
    configured, effective = cpu_list(record['configured']), cpu_list(record['effective'])
    require(effective and (not configured or effective <= configured), 'cgroup cpuset is ineffective')
    return effective


def scheduler_identity(record):
    return record['pid'], record['ticks']


def check_scheduler(record, profile):
    require(record['boot'] == BOOT and all(map(positive_int, scheduler_identity(record))) and
            record['argv'] == profile['argv'] and record['cmdline_sha256'] == cmdline_sha(profile['argv']) and
            record['exe']['sha256'] == profile['digest'] and record['cgroup']['path'] == record['cgroup']['controller_path'] and
            check_cgroup(record['cgroup']) == cpu_list(record['cgroup']['configured']) == {3, 4},
            'scheduler boot, argv, ELF, PID or hard cgroup proof')
    systemd = record['systemd']
    require(systemd['MainPID'] == str(record['pid']) and systemd['ControlGroup'] == record['cgroup']['path'] and
            cpu_list(systemd['AllowedCPUs']) == {3, 4} and
            re.fullmatch(r'[0-9a-f]{32}', systemd['InvocationID']) and int(systemd['InvocationID'], 16) > 0 and
            int(systemd['ExecMainStartTimestampMonotonic']) > 0, 'live systemd cgroup or invocation mismatch')
    siblings = {cpu: cpu_list(record['siblings'][str(cpu)]) for cpu in (2, 3, 4)}
    require(all(cpu in siblings[cpu] and siblings[cpu].intersection({2, 3, 4}) == {cpu} for cpu in siblings)
            and not any(siblings[a] & siblings[b] for a, b in ((2, 3), (2, 4), (3, 4))),
            'CPU 2, CPU 3 and CPU 4 are not distinct physical cores')
    tasks = record['tasks']
    main = tasks[str(record['pid'])]
    require(len(tasks) >= 2 and main['ticks'] == record['ticks'] and main['cpus'] == [3],
            'missing scheduler polling or control thread')
    for tid, task in tasks.items():
        require(tid.isdecimal() and int(tid) > 0 and positive_int(task['ticks']) and task['policy'] == 0 and
                task['cpus'] in ([3], [4], [3, 4]) and task['cpu'] in task['cpus'] and
                task['cgroup'] == '0::' + record['cgroup']['path'] and
                (profile['mode'] == 'stockmask' or task['cpus'] == [3]),
                'scheduler task outside reserved CPUs or cgroup')


def check_scheduler_unchanged(first, last, profile):
    check_scheduler(first, profile)
    check_scheduler(last, profile)
    # last_cpu can move inside an allowed multi-CPU mask, for stockmask.
    def stable(record):
        return dict(record, tasks={tid: {k: v for k, v in task.items() if k != 'cpu'}
                                   for tid, task in record['tasks'].items()})
    require(stable(first) == stable(last), 'scheduler identity, thread set or cgroup drift')


def native_argv(script, name, scheduler, cache_pid=None):
    args = ['sudo', '-n', 'taskset', '-c', '0', 'python3', str(ROOT / 'followup' / script),
            name, *map(str, scheduler_identity(scheduler))]
    return args if cache_pid is None else args + ['--cache-pid', str(cache_pid)]


def native_evidence(directory, name, profile, script, digest, cache_pid=None):
    files = archive_files(directory/'host.tar.gz',
                          {'receipt.json': 3 * 1024**2, 'work.csv': LOG_LIMIT, 'worker.log': LOG_LIMIT})
    rec = json.loads(files['receipt.json'], object_pairs_hook=unique_object)
    check_scheduler_unchanged(rec['scheduler'], rec['after_scheduler'], profile)
    require(re.fullmatch(RUN_ID, name) and rec['name'] == name and rec['mode'] == profile['mode'] and
            rec['boot'] == BOOT and rec['ok'] is True and rec['exit'] == 0 and 'error' not in rec and
            rec['supervisor_sha256'] == digest and rec['argv'] == [IMAGE, str(SECONDS), '-'] and
            read_json(directory/'argv.json') == native_argv(script, name, rec['scheduler'], cache_pid) and
            read_json(directory/'transport.json') == {'exit': 0, 'remote_directory': True},
            'native worker run, transport or derivative identity')
    cache = rec['cache']
    require(cache == rec['after_cache'] and
            (cache is None if cache_pid is None else
             cache['pid'] == cache_pid and positive_int(cache['ticks']) and cache['affinity'] == [4]),
            'native foreground PID, start ticks or CPU-4 scope')
    require(rec['worker_sha256'] == rec['mapped']['elf']['sha256'] == ELF and
            rec['zlib_sha256'] == rec['mapped']['zlib']['sha256'] == ZLIB,
            'native ELF or backing zlib SHA')
    require(0 < rec['start_wall_ns'] < LAUNCH_NS and rec['start_wall_ns'] < rec['end_wall_ns'] < STOP_NS,
            'native wall cutoff')
    samples = []
    cgroup = rec['scheduler']['cgroup']
    first = rec['samples'][0]
    for s in rec['samples']:
        require(s['cpu'] == 2 and s['affinity'] == [2] and s['policy'] == 0 and
                s['pid'] == first['pid'] and positive_int(s['pid']) and
                s['ticks'] == rec['start_ticks'] and positive_int(s['ticks']) and s['tasks'] == [s['pid']] and
                s['uid'] == first['uid'] == [s['uid'][0]] * 4 and positive_int(s['uid'][0]) and
                s['gid'] == first['gid'] == [s['gid'][0]] * 4 and positive_int(s['gid'][0]) and
                s['groups'] == [] and s['caps'] == dict(CapInh=0, CapPrm=0, CapEff=0, CapAmb=0) and
                s['scheduler_cgroup'] == cgroup and s['cgroup'] == first['cgroup'] and
                2 in check_cgroup(s['cgroup']) and s['cgroup']['path'] != cgroup['path'] and
                not s['cgroup']['path'].startswith(cgroup['path'] + '/'),
                'native unprivileged SCHED_OTHER CPU-2 identity or scheduler cgroup')
        counters = s['schedstat'].split()
        require(len(counters) == 3 and all(v.isdecimal() for v in counters), 'bad native schedstat')
        samples.append((s['host_ns'], int(counters[0])))
    work = validate_work(rec, files['work.csv'], files['worker.log'], guest=False, samples=samples)
    require(samples[-1][1] - samples[0][1] <= samples[-1][0] - samples[0][0] + 10_000_000,
            'native CPU time exceeds the single-CPU interval')
    return work, rec['scheduler'], (first['pid'], rec['start_ticks']), cache


def check_guest_runtime(rec, name, runtime_digest):
    staged = rec['software']['files']['runtime']
    live = rec.get('live_runtime')
    require(isinstance(live, dict) and type(runtime_digest) is str and DIGEST.fullmatch(runtime_digest) and
            staged['path'] == live.get('path') == RUNTIME and
            staged['sha256'] == live.get('sha256') == runtime_digest and
            positive_int(staged['inode']) and staged['inode'] == live.get('inode') and
            isinstance(staged['device'], list) and len(staged['device']) == 2 and
            all(type(n) is int and n >= 0 for n in staged['device']) and staged['device'] == live.get('device'),
            'guest staged and live Junction runtime identity')
    argv = rec['argv']
    require(isinstance(argv, list) and len(argv) == 12, 'guest Junction launch arguments')
    uid = re.fullmatch(r'--uid=([1-9][0-9]*)', argv[5])
    gid = re.fullmatch(r'--gid=([1-9][0-9]*)', argv[6])
    require(uid and gid, 'guest Junction launch UID or GID')
    folder = ROOT/'followup/ias'/name
    expected_argv, expected_env = launch_spec(SimpleNamespace(ROOT=ROOT, RUNTIME=RUNTIME_RELATIVE), folder,
                                              SECONDS, SimpleNamespace(pw_uid=int(uid[1]), pw_gid=int(gid[1])))
    require(rec['folder'] == str(folder) and argv == expected_argv and rec['env'] == expected_env,
            'guest Junction launch arguments or environment')


def guest_evidence(directory, name, helper, scheduler_argv, scheduler_digest, *, mode, runtime_digest, overlay=None):
    files = archive_files(directory/'evidence.tar.gz',
                          {'receipt.json': 512 * 1024, 'samples.jsonl': 2 * 1024**2,
                           'work.csv': LOG_LIMIT, 'guest.log': LOG_LIMIT})
    rec = json.loads(files['receipt.json'], object_pairs_hook=unique_object)
    desired = ['sudo', '-n', 'taskset', '-c', '0', 'python3', str(ROOT/'followup'/helper),
               name, str(SECONDS)]
    require(read_json(directory/'command.json') == desired and
            read_json(directory/'exit.json') == {'status': 0, 'remote_directory': True} and
            rec['id'] == name and rec['boot'] == BOOT and rec['ok'] is True and
            rec['reason'] == 'child_exit' and rec['returncode'] == 0 and rec['signal'] is None and
            rec.get('cleanup_error') is None and
            rec['mapped']['worker']['sha256'] == ELF and rec['mapped']['zlib']['sha256'] == ZLIB,
            'guest helper, exit, ELF, zlib or work identity')
    check_guest_runtime(rec, name, runtime_digest)
    launch_ns = rec['launch_wall'] * NS
    require(0 < launch_ns < LAUNCH_NS, 'guest launch cutoff')
    if overlay is not None:
        manifest = dict(path=str(ROOT/'followup'/overlay[0]), sha256=overlay[1])
        require(manifest in rec['software']['manifests'], 'guest did not attest the pinned hardmask overlay')
    sched = rec['scheduler']
    require(sched['argv'] == scheduler_argv and rec['phase']['boot'] == BOOT and
            rec['phase']['iokernel']['pid'] == sched['pid'] and
            rec['phase']['iokernel']['sha256'] == scheduler_digest,
            'guest scheduler identity')
    aff = sched['affinities']
    poller_tid = str(sched['pid'])
    helper_masks = {'twocore': ([3],), 'stockmask': ([3], [4], [3, 4]), 'hw50': ([2],)}[mode]
    require(len(aff) >= 2 and aff.get(poller_tid) == [3] and
            all(tid.isdecimal() and int(tid) > 0 and mask in helper_masks
                for tid, mask in aff.items() if tid != poller_tid),
            'guest supervisor did not verify expected scheduler placement')
    samples = []
    child = rec['child']
    hz = rec.get('witness_hz', GUEST_USER_HZ)
    require(type(hz) is int and hz == GUEST_USER_HZ, 'unexpected process tick frequency')
    previous_ticks = (0, 0)
    for line in files['samples.jsonl'].splitlines():
        s = json.loads(line, object_pairs_hook=unique_object)
        worker, poller = s['worker'], s['scheduler']
        require(s['cpus'] == [4] and worker['cpu'] == 4 and worker['pid'] == child['pid'] and
                worker['start_ticks'] == child['start_ticks'] and
                worker['pgrp'] == worker['session'] == child['pid'] and
                poller['pid'] == sched['pid'] and poller['start_ticks'] == sched['start_ticks'] and
                poller['cpu'] == 3 and worker['state'] not in ('X', 'Z') and poller['state'] not in ('X', 'Z'),
                'guest live process or CPU/scheduler scope')
        ticks = (worker['user_ticks'], worker['system_ticks'])
        require(all(type(current) is int and prior <= current for prior, current in zip(previous_ticks, ticks)),
                'invalid guest process CPU ticks')
        samples.append((s['host_ns'], sum(ticks) * NS // hz))
        previous_ticks = ticks
    work = validate_work(rec, files['work.csv'], files['guest.log'], guest=True, samples=samples)
    require(launch_ns + work.end - work.start < STOP_NS, 'guest stop cutoff')
    return work, (sched['pid'], sched['start_ticks']), (child['pid'], child['start_ticks'])


def names(mode, block):
    epoch = f'jf-wit-{mode}-b{block}'
    return dict(epoch=epoch, host=epoch+'-host', guest=epoch+'-guest',
                co=epoch+'-co', alone=epoch+'-alone')


def ordered_roles(block):
    return ('host', 'guest', 'alone', 'co') if block % 2 else ('co', 'alone', 'guest', 'host')


def rate_floor(ded, co):
    # Exact integer ratio of verified bytes per host monotonic process span.
    return (100 * co.rows[-1][3] * (ded.end - ded.start) >=
            95 * ded.rows[-1][3] * (co.end - co.start))


def cache_checks(raw, pair, mode, block, schedule_digest, guest, host):
    from held_custody import _check_raw, _check_receipts
    from pacing import first_writes
    from study import audit, detail, thresholds

    d = {role: raw/'capacity'/pair[role] for role in ('co', 'alone')}
    results, clock = {}, {}
    for role in ('co', 'alone'):
        folder = d[role]
        rec = _check_receipts(folder, SEEDS[block - 1])
        require(rec['schedule_sha256'] == schedule_digest and
                rec['start_wall_ns'] < LAUNCH_NS and rec['end_wall_ns'] < STOP_NS,
                f'{role} frozen schedule or client cutoffs')
        rows = _check_raw(folder, rec['origin_ns'], schedule_digest)
        require(rows['rows'] == RATE * SERVICE_SECONDS, f'{role} 24-second GET row count')
        r = audit(dict(case=folder.name, mode=mode, epoch=pair['epoch']))
        require(r['scheduled'] == rows['rows'], f'{role} cache accounting differs')
        results[role] = dict(full=r, pacing={}, overlap={})
        clock[role] = dict(rec, end_ns=rows['max_completion_ns'])
    a, b = (r for r in ordered_roles(block) if r in d)
    require(clock[a]['end_ns'] < clock[b]['origin_ns'] and clock[a]['end_wall_ns'] < clock[b]['start_wall_ns'],
            'cache trial order or overlapping client intervals')

    analysis = read_json(d['co']/'analysis.json')
    common = joint_progress(guest, host, analysis['common_server_window_ns'])
    intersection = common.copy()
    # Apply the existing client-side gates to each worker's proven live interval
    # and the stricter shared production interval, using the same paired GETs.
    for label, window in [('guest', guest), ('host', host), ('common', None)]:
        evidence = (dict(first_verified_ns=window.ready, last_verified_ns=window.last_live)
                    if window else intersection)
        subset = detail(d['co'], d['alone'], evidence)
        writes = first_writes(d['co'], d['alone'], evidence)
        for role, metrics, pacing in zip(('co', 'alone'), subset, writes, strict=True):
            results[role]['overlap'][label] = dict(client_bounds_ns=thresholds(d['co'], evidence), **metrics)
            results[role]['pacing'][label] = pacing
    qualifies = all(r['full']['gate'] and
                    all(m['subset_gate'] for m in r['overlap'].values()) and
                    all(min(p['full_write'], p['overlap_write']) >= .99 for p in r['pacing'].values())
                    for r in results.values())
    return dict(qualifies=qualifies, arms=results, simultaneous=common)


def reference_inputs(folder, mode, requested_sha):
    import two_study

    require(type(requested_sha) is str and DIGEST.fullmatch(requested_sha),
            'pin the authorizing held-decision.json SHA-256')
    decision = read_json(folder/'held-decision.json')
    require(file_sha(folder/'held-decision.json') == requested_sha and decision['stage'] == 'held' and
            decision['qualifying_modes'].get(mode) is True,
            'held decision hash or selected two-core mode is not positive')

    seal = read_json(folder/'held-plan.json')
    modes = seal['contract']['modes']
    require(modes in (['hw50', 'twocore'], ['hw50', 'stockmask'], ['hw50', 'twocore', 'stockmask']) and
            mode in modes and seal['contract'] == two_study.contract('held', modes),
            'held plan does not match frozen profiles, treatment or seeds')
    cells = read_json(folder/'held-cells.json')
    stock = [row for row in cells if row['mode'] == 'hw50' and row['co'] is True]
    require(len(stock) == 5 and len(cells) == 10 * len(modes), 'expected five stock held co rows')
    with (folder/'held-cells.csv').open(newline='') as stream:
        stock_csv = [r for r in csv.DictReader(stream) if r['mode'] == 'hw50' and r['co'] == 'True']
    require(len(stock_csv) == 5, 'missing or duplicate held stock CSV rows')
    evidence = []
    raw = two_study.raw
    runtime_digest = read_json(raw/'server-software.json')[RUNTIME]
    from worker_profiles import verify_config

    for b, row in enumerate(stock, 1):
        name = f'jf-twoheld-b{b}-hw50-co'
        expected = dict(case=name, epoch=name.removesuffix('-co'), co=True, stage='held',
                        block=b, mode='hw50', treatment='hw50', rate=RATE, seed=79600+b,
                        ded=name.removesuffix('-co')+'-ded', be_delay=1, output='file',
                        plan_sha256=file_sha(folder/'held-plan.json'))
        require(row == expected and decision['gates'].get(name) is True, 'held stock row scope')
        directory = raw/'ias/guests'/name
        work, _, _ = guest_evidence(directory, name, 'guest_file_hw_1.py', two_study.expected('hw'), STOCK,
                                    mode='hw50', runtime_digest=runtime_digest)
        verify_config(name, 'hw50', 'file', 1)
        matches = [r for r in stock_csv if r['case'] == name]
        require(len(matches) == 1 and matches[0]['block'] == str(b) and matches[0]['rate'] == str(RATE) and
                math.isclose(float(matches[0]['worker_mib_s']), work.mib_s, rel_tol=1e-12),
                'held stock CSV work differs from raw guest')
        evidence.append(dict(case=name, bytes=work.rows[-1][3], span_ns=work.end - work.start,
                             mib_s=work.mib_s, archive_sha256=file_sha(directory/'evidence.tar.gz')))
    reference = dict(files={name: file_sha(folder/name) for name in
                            ('held-decision.json', 'held-plan.json', 'held-cells.json', 'held-cells.csv')},
                     stock_co=evidence)
    return reference, seal['contract']['inputs'][mode]


def guest_retains(reference, work):
    return all(100 * work.rows[-1][3] * r['span_ns'] >= 95 * r['bytes'] * (work.end - work.start)
               for r in reference['stock_co'])


def options(argv, name, short=None):
    result = []
    for i, arg in enumerate(argv):
        if arg.startswith(name+'='):
            result.append(arg.split('=', 1)[1])
        elif arg == name or short is not None and arg == short:
            require(i+1 < len(argv), f'missing {name} argument')
            result.append(argv[i+1])
    return result


def startup_argv(state, spec):
    argv = state['argv']
    target = spec['argv']
    require(type(argv) is list and argv[-len(target):] == target and
            argv[-len(target)-3:-len(target)] in (['/usr/bin/taskset', '-c', '3'], ['taskset', '-c', '3']),
            'scheduler first exec does not carry CPU-3 taskset and the sealed argv')
    wrapper = argv[:-len(target)-3]
    require(wrapper and Path(wrapper[0]).name == 'systemd-run' and '--scope' not in wrapper,
            'missing startup systemd service command')
    unit = options(wrapper, '--unit')
    props = [p.removeprefix('AllowedCPUs=') for p in options(wrapper, '--property', '-p')
             if p.startswith('AllowedCPUs=')]
    require(len(unit) == 1 and re.fullmatch(r'[a-zA-Z0-9_.@-]+', unit[0]) and
            len(props) == 1 and cpu_list(props[0]) == {3, 4},
            'missing startup unit or exact AllowedCPUs=3,4')
    return unit[0] if unit[0].endswith('.service') else unit[0]+'.service'


def check_start(record, scheduler, spec, deployment):
    state = record['state']
    launch = record['launch']
    unit = startup_argv(state, spec)
    require(state['boot'] == BOOT and int(state['pid']) == scheduler['pid'] and
            int(state['start_ticks']) == scheduler['ticks'] and
            scheduler['cgroup']['path'].endswith('/'+unit),
            'startup PID, start ticks, boot or live cgroup unit differs')
    args = launch['args']
    starter = str(ROOT/'followup'/('start_'+spec['mode']+'.py'))
    require(args[:-1] == ['sudo', '-n', 'python3', starter, 'start',
                           str(ROOT/'current-placement.json'), 'server', '--launch-token']
            and re.fullmatch('[0-9a-f]{32}', args[-1]) and
            json.loads(launch['output'].strip().splitlines()[-1], object_pairs_hook=unique_object) == state,
            'startup command receipt and actual phase state differ')
    require(Path(starter).name in deployment, 'unpinned hardmask starter')
    paths = {str(ROOT/'followup'/name) for name in deployment}
    for arg in state['argv'][:-len(spec['argv'])]:
        if arg.startswith(str(ROOT/'followup')+'/') and arg.endswith('.py'):
            require(arg in paths, 'startup used an unsealed helper')
    return unit


def valid_file_pin(name, digest):
    return (re.fullmatch(r'[a-zA-Z0-9_.-]+', name) and name not in ('.', '..') and
            type(digest) is str and DIGEST.fullmatch(digest))


def staged_names(overlay, spec):
    require(type(overlay) is str and re.fullmatch(r'[a-zA-Z0-9_-]+[.]json', overlay)
            and overlay not in ('software.json', 'ias-software.json'), 'invalid hardmask overlay name')
    mode = spec['mode']
    variant = {f'start_{mode}.py', f'record_{mode}.py', f'host_{mode}.py', f'guest_file_{mode}_1.py',
               f'foreground-{mode}.config', overlay}
    pins = spec.get('pins')
    require(isinstance(pins, dict) and variant <= pins.keys() and
            all(valid_file_pin(name, digest) for name, digest in pins.items()),
            'held profile lacks valid hardmask helper, configuration or overlay pins')
    return sorted(pins.keys() | {'software.json', 'ias-software.json', 'host_service.py', 'guest_worker.py'})


def check_deployment(inputs, overlay, spec):
    names = staged_names(overlay, spec)
    for name, digest in spec['pins'].items():
        require(inputs.get(name) == digest, f'deployment differs from held profile pin for {name}')
    require(set(names) <= inputs.keys() and all(valid_file_pin(p, h) for p, h in inputs.items()) and
            inputs['guest_worker.py'] == SUPERVISOR and inputs['host_service.py'] == HOST_SHA,
            'missing or invalid profile helper/overlay digest')


def preflight(remote, overlay, spec):
    """Capture exact deployed files' digests, plus any variant bootstrap helper."""
    from configs import server, svcroot
    names = staged_names(overlay, spec)
    # Some variants use another mount-namespace helper. Preserve its pin if present.
    result = remote(server, ['python3', '-c', """import hashlib,json,sys
from pathlib import Path
base=Path(sys.argv[1])
names=set(sys.argv[3:])|{p.name for p in base.glob('isolate*'+sys.argv[2]+'*.py')}
out={}
for name in sorted(names):
 p=base/name
 if p.resolve(strict=True)!=p or not p.is_file():raise ValueError(name)
 with p.open('rb') as stream:out[name]=hashlib.file_digest(stream,'sha256').hexdigest()
print(json.dumps(out))""", svcroot, spec['mode'], *names])
    digests = json.loads(result, object_pairs_hook=unique_object)
    require(digests['host_service.py'] == HOST_SHA, 'native parser dependency differs from frozen stock')
    return digests


def validate_overlay(primary, overlay, spec, runtime_digest):
    require(overlay == dict(primary, **{spec['argv'][0]: spec['digest']}) and
            primary.get(str(ROOT/'baseline/lib/caladan/iokerneld')) == STOCK,
            'hardmask overlay does not extend the stock software manifest with the exact scheduler')
    require(type(runtime_digest) is str and DIGEST.fullmatch(runtime_digest) and
            primary.get(RUNTIME) == runtime_digest, 'deployed Junction runtime differs from the stock pin')


def runtime_inputs(mode, folder, requested_sha, overlay):
    reference, held_profile_sha = reference_inputs(folder, mode, requested_sha)
    profile_data = (folder/(mode+'-profile.json')).read_bytes()
    profile_sha = sha(profile_data)
    require(profile_sha == held_profile_sha, 'selected profile differs from held profile hash')
    spec = validate_profile(mode, json.loads(profile_data, object_pairs_hook=unique_object))
    original = (HERE/'native_control.py').read_bytes()
    derivative = native_derivative(original, mode, spec)
    derivative_sha = sha(derivative)
    return dict(schema=1, mode=mode, rate=RATE, seconds=SERVICE_SECONDS, worker_seconds=SECONDS,
                seeds=list(SEEDS), order=[list(ordered_roles(i)) for i in range(1, 4)],
                profile_sha256=profile_sha, scheduler=spec, plan_authority=reference, overlay=overlay,
                native_source_sha256=NATIVE_SHA, native_sha256=derivative_sha,
                native_script=f'witness_{mode}_{derivative_sha[:16]}.py'), derivative


def schedule_hash(seed):
    from tempfile import TemporaryDirectory
    from capacity_trial import schedule

    with TemporaryDirectory() as tmp:
        path = Path(tmp)/'schedule.tsv'
        require(schedule(path, RATE, SERVICE_SECONDS, 0, 1, 'sync', seed) == RATE * SERVICE_SECONDS,
                'frozen schedule length')
        return file_sha(path)


CACHE_FILES = ('0.csv', '0.tsv', 'analysis.json', 'counts.json', 'digests.json', 'group-result.json',
               'group.json', 'provenance.json', 'trial.json')
SERVICE_FILES = ('verified-server.json', 'controller-end.json', 'host.tar.gz', 'command.json')
HOST_FILES = ('host.tar.gz', 'argv.json', 'transport.json')
GUEST_FILES = ('evidence.tar.gz', 'command.json', 'exit.json')


def evidence_hashes(raw, block_dir, pair):
    roots = [(raw/'capacity'/pair[role], CACHE_FILES) for role in ('co', 'alone')]
    roots.extend((raw/'ias/guests'/pair[role], GUEST_FILES) for role in ('co', 'guest'))
    roots.extend((block_dir/'native'/pair[role], HOST_FILES) for role in ('co', 'host'))
    roots.extend([(raw/'services'/pair['epoch'], SERVICE_FILES),
                  (block_dir, ('startup.json', 'teardown.json', 'timeline.json'))])
    return {str((directory/name).relative_to(raw)): file_sha(directory/name)
            for directory, files in roots for name in files}


def ordered_timeline(record, roles, sealed_ns):
    require([r['role'] for r in record] == list(roles), 'block role order differs from the plan')
    cursor = sealed_ns
    for row in record:
        require(cursor < row['start_ns'] < LAUNCH_NS and
                row['start_ns'] < row['end_ns'] < STOP_NS, 'block order, overlapping roles or cutoff')
        cursor = row['end_ns']
    return cursor


def foreground(raw, pair, spec):
    from configs import BASE_CFG

    directory = raw/'services'/pair['epoch']
    rec = read_json(directory/'verified-server.json')
    launch = json.loads(archive_files(directory/'host.tar.gz', {'launch.json': 512 * 1024})['launch.json'],
                        object_pairs_hook=unique_object)
    expected_cfg = BASE_CFG.replace('enable_directpath qs', 'runtime_qdelay_us 50\nenable_directpath qs')
    require(rec['boot'] == BOOT and rec['instance'] == pair['epoch'] and rec['stack'] == 'junction' and
            rec['port'] == 44141 and rec['threads'] == 1 and rec['mapping_scope'] == 'junction_guest' and
            rec['scheduler_argv'] == launch['scheduler_argv'] == spec['argv'] and
            rec['phase']['iokernel']['sha256'] == spec['digest'] and launch['config_text'] == expected_cfg,
            'foreground instance, stock cache configuration or scheduler scope')
    cmd = read_json(directory/'command.json')
    require(cmd[:6] == ['sudo', '-n', 'taskset', '-c', '0', 'python3'] and
            cmd[6] == str(ROOT/'followup'/('host_'+spec['mode']+'.py')) and
            cmd[7:] == ['junction', pair['epoch'], '44141', '180', '--cpu', '4', '--control-port', '42',
                        '--threads', '1', '--launch-token', rec['launch_token']],
            'foreground launch command')
    return rec


def worker_order(intervals, roles):
    for a, b in zip(roles, roles[1:]):
        require(intervals[a][1] < intervals[b][0], f'server-clock scope overlaps: {a} and {b}')


def replay_block(raw, directory, plan, block, cursor, runtime_digest):
    from worker_profiles import verify_config

    pair = names(plan['mode'], block)
    spec = plan['scheduler']
    expected_roles = ordered_roles(block)
    scope = 'custody'
    status = dict(block=block, seed=SEEDS[block - 1], passed=False)
    try:
        closure = read_json(directory/'closure.json')
        require(closure['plan_sha256'] == file_sha(directory.parent/'plan.json') and
                closure['files'] == evidence_hashes(raw, directory, pair),
                'missing or changed block evidence')
        cursor = ordered_timeline(read_json(directory/'timeline.json'), expected_roles, cursor)
        scope = 'foreground'
        cache = foreground(raw, pair, spec)
        from two_study import verify_topology_snapshot
        from campaign import two_group,check_two_application
        topology=verify_topology_snapshot(pair['epoch'],plan['mode'],read_json(directory/'teardown.json'))
        for role in ('co','guest'):
            members=archive_files(raw/'ias/guests'/pair[role]/'evidence.tar.gz',
                                  {'receipt.json':512*1024,'samples.jsonl':2*1024**2})
            receipt=json.loads(members['receipt.json'],object_pairs_hook=unique_object)
            sched=receipt['scheduler'];group=two_group(sched)
            require(group==topology['group'],'guest and cache reservations differ')
            check_two_application(receipt['guest_at_spawn'],group,spawn=True)
            for line in members['samples.jsonl'].splitlines():
                row=json.loads(line,object_pairs_hook=unique_object)
                require(row['guest_cgroup_before']==group and two_group(row['scheduler'])==group and
                        all(row['scheduler'][k]==sched[k] for k in ('pid','start_ticks','argv','siblings')),
                        'guest placement or scheduler changed during an overlapping sample')
                check_two_application(row['guest_placement'],group)
        status['topology']=topology
        scope = 'host dedicated'
        script, digest = plan['native_script'], plan['native_sha256']
        h_ref, scheduler, h_ref_id, _ = native_evidence(directory/'native'/pair['host'], pair['host'],
                                                        spec, script, digest)
        check_start(read_json(directory/'startup.json'), scheduler, spec, plan['deployment'])
        scope = 'guest dedicated'
        mode = plan['mode']
        helper = f'guest_file_{mode}_1.py'
        gdir = raw/'ias/guests'
        overlay = (plan['overlay'], plan['deployment'][plan['overlay']])
        g_ref, g_ref_sched, g_ref_id = guest_evidence(gdir/pair['guest'], pair['guest'], helper,
                                                     spec['argv'], spec['digest'], mode=mode,
                                                     runtime_digest=runtime_digest, overlay=overlay)
        verify_config(pair['guest'], mode, 'file', 1)
        require(g_ref_sched == scheduler_identity(scheduler), 'guest dedicated used a different scheduler')
        scope = 'co-run host and guest'
        h, h_sched, h_id, live_cache = native_evidence(directory/'native'/pair['co'], pair['co'],
                                                      spec, script, digest, cache['pid'])
        check_scheduler_unchanged(scheduler, h_sched, spec)
        g, g_sched, g_id = guest_evidence(gdir/pair['co'], pair['co'], helper,
                                         spec['argv'], spec['digest'], mode=mode,
                                         runtime_digest=runtime_digest, overlay=overlay)
        verify_config(pair['co'], mode, 'file', 1)
        services = {role: read_json(raw/'capacity'/pair[role]/'analysis.json')['common_server_window_ns']
                    for role in ('co', 'alone')}
        foreground_ticks = cache.get('foreground', {}).get('start_ticks')
        require(g_sched == scheduler_identity(h_sched) and
                cache['phase']['iokernel']['pid'] == h_sched['pid'] == cache['scheduler']['pid'] and
                cache['scheduler']['start_ticks'] == h_sched['ticks'] and
                (foreground_ticks is None or foreground_ticks == live_cache['ticks']) and
                len({h_ref_id, g_ref_id, h_id, g_id, (cache['pid'], live_cache['ticks']), g_sched}) == 6 and
                len({h_id[0], g_id[0], cache['pid']}) == 3,
                'co-run jobs or foreground/guest/scheduler PID and start tick scope')
        scope = 'reference order'
        worker_order(dict(services, host=[h_ref.start, h_ref.end], guest=[g_ref.start, g_ref.end]),
                     expected_roles)
        scope = 'full and overlapping cache gates'
        result = cache_checks(raw, pair, mode, block, schedule_hash(SEEDS[block - 1]), g, h)
        host_ok = rate_floor(h_ref, h)
        guest_ok = guest_retains(plan['plan_authority'], g)
        reference_max = max(r['mib_s'] for r in plan['plan_authority']['stock_co'])
        status.update(cache=result, host=dict(dedicated_mib_s=h_ref.mib_s, co_mib_s=h.mib_s,
                                             ratio=h.mib_s/h_ref.mib_s, passed=host_ok),
                      guest=dict(dedicated_mib_s=g_ref.mib_s, co_mib_s=g.mib_s,
                                 max_held_stock_co_mib_s=reference_max,
                                 ratio=g.mib_s/reference_max, passed=guest_ok),
                      scheduler=dict(pid=h_sched['pid'], start_ticks=h_sched['ticks'],
                                     argv=h_sched['argv'], exe=h_sched['exe']['sha256'],
                                     cgroup=h_sched['cgroup'], bootstrap_cpus=[3]),
                      passed=bool(result['qualifies'] and host_ok and guest_ok))
        status['failed_gates'] = [name for name, ok in
                                  [('cache', result['qualifies']), ('host retention', host_ok),
                                   ('guest retention', guest_ok)] if not ok]
    except (ValueError, RuntimeError, OSError, KeyError, TypeError, IndexError, tarfile.TarError) as exc:
        status.update(scope=scope, error=f'{type(exc).__name__}: {exc}')
        failure = directory.parent/f'b{block}-failure.json'
        if failure.is_file():
            status['acquisition_error'] = read_json(failure)['error']
    return status, cursor


def replay(mode, folder, raw, run_dir, requested_sha=None):
    plan = read_json(run_dir/'plan.json')
    held_sha = plan['plan_authority']['files']['held-decision.json']
    if requested_sha is not None:
        require(held_sha == requested_sha, 'sealed held output hash differs from user pin')
    inputs, generated = runtime_inputs(mode, folder, held_sha, plan['overlay'])
    check_deployment(plan['deployment'], inputs['overlay'], inputs['scheduler'])
    require(plan == dict(inputs, deployment=plan['deployment'], sealed_ns=plan['sealed_ns']) and
            0 < plan['sealed_ns'] < LAUNCH_NS and
            (run_dir/plan['native_script']).read_bytes() == generated,
            'mode, plan, held inputs or generated native derivative changed')
    for name in ('software.json', plan['overlay']):
        require(file_sha(run_dir/name) == plan['deployment'][name], 'overlay or base manifest SHA changed')
    runtime_digest = read_json(raw/'server-software.json')[RUNTIME]
    validate_overlay(read_json(run_dir/'software.json'), read_json(run_dir/plan['overlay']), plan['scheduler'],
                     runtime_digest)
    cursor = plan['sealed_ns']
    results = []
    for block in range(1, 4):
        result, cursor = replay_block(raw, run_dir/f'b{block}', plan, block, cursor, runtime_digest)
        results.append(result)
    return dict(mode=mode, passed=all(r['passed'] for r in results), blocks=results,
                held_decision_sha256=held_sha, plan_sha256=file_sha(run_dir/'plan.json'),
                cpu_accounting=dict(scheduler_reservation=[3, 4], host_batch_cpu=2, client_cpu=8,
                                    shared_housekeeping='CPU 0 supervision, system housekeeping, and machine-wide ksched setup are outside the service reservation.'),
                work_rate='verified 64 KiB units per launch-through-exit server monotonic second')


def native_launch(block_dir, plan, name, state, cache_pid=None):
    import subprocess
    import time
    from configs import server, svcroot
    from remote_trial import capture_role, ssh

    directory = block_dir/'native'/name
    directory.mkdir(parents=True, exist_ok=False)
    args = native_argv(plan['native_script'], name, dict(pid=int(state['pid']), ticks=int(state['start_ticks'])),
                       cache_pid)
    save_json(directory/'argv.json', args)
    rc = None
    with (directory/'supervisor.log').open('xb') as log:
        try:
            rc = subprocess.run(ssh(server, args), stdout=log, stderr=subprocess.STDOUT, timeout=30).returncode
        finally:
            path = svcroot+'/two-witness/'+name
            exists = subprocess.run(ssh(server, ['sudo', '-n', 'test', '-d', path]), timeout=8).returncode == 0
            save_json(directory/'transport.json', dict(exit=rc, remote_directory=exists))
            if exists:
                deadline = time.monotonic()+13
                while subprocess.run(ssh(server, ['sudo', '-n', 'test', '-s', path+'/receipt.json']),
                                     timeout=5).returncode and time.monotonic() < deadline:
                    time.sleep(.25)
                capture_role(server, path, directory/'host.tar.gz')
    require(rc == 0 and exists, f'native compressor failed: {name}')


def run_block(raw, out, run_dir, plan, block):
    import concurrent.futures
    import contextlib
    import threading
    import time
    from campaign import guest
    from capacity_trial import case
    from configs import get, ops, phase
    from remote_trial import check_live, service, stats
    from study import PORT, summarize
    from worker_profiles import profile

    mode = plan['mode']
    pair = names(mode, block)
    directory = run_dir/f'b{block}'
    directory.mkdir(mode=0o700, exist_ok=False)
    roles = ordered_roles(block)
    timeline = []
    helper = profile(mode, 'file', 1)

    @contextlib.contextmanager
    def arm(role):
        check_live()
        start = time.time_ns()
        try:
            yield
        finally:
            timeline.append(dict(role=role, start_ns=start, end_ns=time.time_ns()))

    @contextlib.contextmanager
    def workers(folder, identities, background):
        require(folder.name == pair['co'] and len(identities) == 1 and background is None,
                'incorrect co-run experiment scope')
        stop = threading.Event()

        def after_delay(call, *args):
            if stop.wait(7):
                raise ValueError('cache run ended before the co-launch')
            return call(*args)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(after_delay, guest, pair['co'], SECONDS, helper),
                    pool.submit(after_delay, native_launch, directory, plan, pair['co'], state,
                                identities[0]['pid'])]
            try:
                yield
            finally:
                stop.set()
                for job in jobs:
                    job.result(timeout=75)

    def dedicated(role):
        with arm(role):
            if role == 'host':
                native_launch(directory, plan, pair[role], state)
            else:
                guest(pair[role], SECONDS, helper)

    def cache_arms():
        with service('junction', pair['epoch'], PORT, seconds=180, junction_profile=mode) as epoch:
            for role in (r for r in roles if r in ('alone', 'co')):
                with arm(role):
                    before = stats(PORT)
                    d = case(pair[role], 'isolated', [PORT], RATE, 'sync', SEEDS[block - 1], SERVICE_SECONDS,
                             epochs=[epoch], observer=workers if role == 'co' else None)
                    after = stats(PORT)
                    q = summarize(d)
                    save_json(d/'counts.json', dict(before=before, after=after, n=q['per_service'][0]['n']))

    previous = set(out.glob('slow-start-*.json'))
    mapping_pattern = mode+'-live-mapping-*.json'
    previous_mapping = set(out.glob(mapping_pattern))
    try:
        require(preflight(get, plan['overlay'], plan['scheduler']) == plan['deployment'],
                'deployment drift before block launch')
        with phase(mode):
            state = read_json(ops/'current-scheduler.json')
            startup_argv(state, plan['scheduler'])
            new = set(out.glob('slow-start-*.json')) - previous
            require(len(new) == 1, 'expected a fresh hardmask scheduler launch receipt')
            save_json(directory/'startup.json', dict(state=state, launch=read_json(new.pop())))
            if block % 2:
                dedicated('host')
                dedicated('guest')
            cache_arms()
            if not block % 2:
                dedicated('guest')
                dedicated('host')
        mapping = set(out.glob(mapping_pattern)) - previous_mapping
        require(len(mapping) == 1, 'missing scheduler shutdown mapping')
        save_json(directory/'teardown.json', read_json(mapping.pop()))
        require(preflight(get, plan['overlay'], plan['scheduler']) == plan['deployment'],
                'deployment drift during block')
    finally:
        save_json(directory/'timeline.json', timeline)
    save_json(directory/'closure.json', dict(plan_sha256=file_sha(run_dir/'plan.json'),
                                            files=evidence_hashes(raw, directory, pair)))


def run(mode, folder, raw, run_dir, requested_sha, overlay):
    from configs import OUT, get, put, server, svcroot
    from remote_trial import check_live
    import time

    # Require the held decision before any deployment or workload action.
    inputs, generated = runtime_inputs(mode, folder, requested_sha, overlay)
    check_live()
    deploy = preflight(get, overlay, inputs['scheduler'])
    check_deployment(deploy, overlay, inputs['scheduler'])
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    script = run_dir/inputs['native_script']
    with script.open('xb') as stream:
        stream.write(generated)
    for name in ('software.json', overlay):
        with (run_dir/name).open('x') as stream:
            stream.write(get(server, ['cat', svcroot+'/'+name]))
        require(file_sha(run_dir/name) == deploy[name], 'software manifest changed before sealing')
    validate_overlay(read_json(run_dir/'software.json'), read_json(run_dir/overlay), inputs['scheduler'],
                     read_json(raw/'server-software.json')[RUNTIME])
    plan = dict(inputs, deployment=deploy, sealed_ns=time.time_ns())
    save_json(run_dir/'plan.json', plan)
    put(server, script, svcroot+'/'+script.name)
    require(get(server, ['sha256sum', svcroot+'/'+script.name]).split()[0] == inputs['native_sha256'],
            'deployed witness derivative differs')
    for block in range(1, 4):
        try:
            run_block(raw, OUT, run_dir, plan, block)
        except (ValueError, RuntimeError, OSError, KeyError, SubprocessError, tarfile.TarError) as exc:
            save_json(run_dir/f'b{block}-failure.json', dict(block=block, error=f'{type(exc).__name__}: {exc}'))
            # A failed cleanup can leave the pair unsafe for another scope.
            break
    return replay(mode, folder, raw, run_dir, requested_sha)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('run', 'replay'))
    parser.add_argument('mode', choices=MODES)
    parser.add_argument('--held-sha256', help='SHA-256 of the authorizing held-decision.json')
    parser.add_argument('--overlay', help='basename of the deployed SHA-pinned hardmask software overlay')
    args = parser.parse_args()
    if args.action == 'run' and (not args.held_sha256 or not args.overlay):
        parser.error('run requires --held-sha256 and --overlay')
    try:
        from configs import OUT, raw
        folder = OUT/'two-core'
        run_dir = folder/'witness'/args.mode
        if args.action == 'run':
            result = run(args.mode, folder, raw, run_dir, args.held_sha256, args.overlay)
        else:
            result = replay(args.mode, folder, raw, run_dir, args.held_sha256)
    except (ValueError, RuntimeError, OSError, KeyError, TypeError, IndexError, SubprocessError, tarfile.TarError) as exc:
        result = dict(mode=args.mode, passed=False, scope='prerequisites or seal', error=f'{type(exc).__name__}: {exc}')
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())

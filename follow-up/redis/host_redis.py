"""Supervise one foreground Redis epoch on the pinned amd114 Linux boot.

Run as an ordinary user:
    python3 host_redis.py EPOCH PORT SECONDS CPU [--threads N]

EPOCH is 1–76 ASCII letters, digits, underscores or hyphens, starting with a
letter or digit. PORT is 42000–47999 and SECONDS is 15–1800. Use CPU 4 for
the normal experiment. Each explicit CPU 4–7 selects one CPU for all
threads of that instance. N is 1 (default) or 4 Redis I/O threads, with
the stock write-only threading setting.

The fixed root is /users/jahnke/junction-dec02-stretch-329924/server/followup.
Extract the pinned Redis 7 packages under redis-bin. Supply redis-software.json
as an object mapping absolute executable and library paths to SHA-256
digests, including the system libraries and ELF interpreter used by Redis.
Paths may use Linux library symlinks. The Redis executable's resolved path
must stay inside redis-bin. The staging tree and manifest must stay in place.

Create an empty stop file in redis-epochs/EPOCH to request shutdown. Wait for
state.json phase "ready" before connecting to 10.10.1.1:PORT. The directory
must be new for each invocation. It contains service.log (combined Redis
output), atomic state.json (latest progress), and atomic receipt.json (final
result). JSON includes epoch, settings (bind, port, seconds, cpu, io_threads,
and exact Redis options), uid, phase, pid, launch argv, host and software
evidence (including version), wall and monotonic nanosecond times, reason,
returncode, cleanup and errors. Fields for stages not reached may be null or
absent. A verified epoch also has process.json with start ticks, group/session
IDs, exact command line, listening socket, thread CPU masks, and mapped file
paths, inodes and hashes. The receipt retains partial process evidence when
verification fails. The ready timestamp stays fixed while updated timestamps
track progress.

Exit 0 means a verified service stopped cleanly on the file request. An
unexpected exit, elapsed watchdog, supervisor signal, invalid preflight,
or forced cleanup exits nonzero. CLI and directory creation errors go to
stderr. Once an epoch exists, failure diagnostics also go into the receipt.
Cleanup records signals sent and whether the leader timed out after TERM.
The runtime watchdog reserves cleanup time before the 2026-12-03 07:30 ET cutoff.
"""
import argparse
import datetime
import hashlib
import json
import os
import platform
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path('/users/jahnke/junction-dec02-stretch-329924/server/followup')
BOOT = '55c9e9ad-ad82-4822-b0e4-807c6e312591'
NIC = 'enp65s0f0np0'
IP = '10.10.1.1'
PROC = Path('/proc')
SYS_MODULE = Path('/sys/module')
TASKSET = '/usr/bin/taskset'
ENV = '/usr/bin/env'
IP_TOOL = '/usr/sbin/ip'
SYSTEM_LIBS = (Path('/usr/lib'), Path('/usr/lib64'), Path('/lib'), Path('/lib64'))
STAGED_LIBS = ('usr/lib/x86_64-linux-gnu', 'lib/x86_64-linux-gnu', 'usr/lib', 'lib')
LAUNCH_BY = datetime.datetime.fromisoformat('2026-12-03T07:15:00-05:00').timestamp()
CUTOFF = datetime.datetime.fromisoformat('2026-12-03T07:30:00-05:00').timestamp()
STARTUP = 10
TERM_GRACE = 4
KILL_GRACE = 5
POLL = 0.1
CLEANUP_BUDGET = TERM_GRACE + KILL_GRACE + 1
EXEC_ENV = {'LC_ALL': 'C'}
REDIS_READY = re.compile(rb'\* Ready to accept connections(?: tcp)?\s*$')


class EpochError(Exception):
    """A failed precondition, verification or epoch."""


def require(condition, message):
    if not condition:
        raise EpochError(message)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('epoch')
    parser.add_argument('port', type=int, metavar='PORT')
    parser.add_argument('seconds', type=int, metavar='SECONDS')
    parser.add_argument('cpu', type=int, choices=range(4, 8))
    parser.add_argument('--threads', type=int, choices=(1, 4), default=1)
    args = parser.parse_args(argv)
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,75}', args.epoch):
        parser.error('invalid EPOCH')
    if not 42000 <= args.port <= 47999:
        parser.error('PORT must be between 42000 and 47999')
    if not 15 <= args.seconds <= 1800:
        parser.error('SECONDS must be between 15 and 1800')
    return args


def owned_epoch(root, name):
    require(root.resolve(strict=True) == root, f'noncanonical root: {root}')
    parent = root / 'redis-epochs'
    parent.mkdir(mode=0o700, exist_ok=True)
    metadata = parent.lstat()
    require(stat.S_ISDIR(metadata.st_mode) and metadata.st_uid == os.geteuid()
            and not metadata.st_mode & 0o022, f'unsafe epoch parent: {parent}')
    folder = parent / name
    folder.mkdir(mode=0o700)
    return folder


def dump(path, data):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, encoding='utf-8',
                                     delete=False) as pending:
        try:
            json.dump(data, pending, indent=2, sort_keys=True)
            pending.write('\n')
            pending.close()
            os.replace(pending.name, path)
        finally:
            Path(pending.name).unlink(missing_ok=True)


def timestamps():
    return {'wall_ns': time.time_ns(), 'monotonic_ns': time.monotonic_ns()}


def capture(argv, env=EXEC_ENV, pass_fds=()):
    result = subprocess.run(argv, env=env, pass_fds=pass_fds, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, timeout=5, check=False)
    require(result.returncode == 0, f'{argv!r} exited {result.returncode}: {result.stdout.strip()}')
    return result.stdout


def check_data_ip(addresses):
    matches = [
        (interface, addr)
        for interface in addresses
        for addr in interface.get('addr_info', [])
        if addr.get('family') == 'inet' and addr.get('local') == IP
    ]
    require(len(matches) == 1, f'expected exactly one IPv4 assignment of {IP}')
    interface, addr = matches[0]
    require(interface['ifname'] == NIC and 'UP' in interface.get('flags', [])
            and addr.get('prefixlen') == 24 and addr.get('scope') == 'global',
            f'expected {IP}/24 on active {NIC}, got {interface["ifname"]}: {addr}')
    return dict(interface=NIC, ifindex=interface['ifindex'], address=addr)


def check_time(seconds):
    now = time.time()
    require(now < LAUNCH_BY, '07:15 ET launch cutoff reached')
    require(now + seconds + CLEANUP_BUDGET < CUTOFF,
            'epoch and cleanup would overrun the host cutoff')


def check_host(cpu, seconds, evidence):
    host = platform.uname()
    evidence.update(system=host.system, arch=host.machine, kernel=host.release,
                    hostname=host.node, target='amd114')
    require((host.system, host.machine) == ('Linux', 'x86_64'), 'requires x86_64 Linux')
    evidence['boot_id'] = (PROC / 'sys/kernel/random/boot_id').read_text().strip()
    require(evidence['boot_id'] == BOOT, f'unexpected boot: {evidence["boot_id"]}')
    check_time(seconds)
    evidence['custom_modules'] = sorted(
        {path.name for path in SYS_MODULE.iterdir()} & {'ksched', 'fake_idle'}
    )
    require(not evidence['custom_modules'], f'custom scheduler modules: {evidence["custom_modules"]}')
    evidence['allowed_cpus'] = sorted(os.sched_getaffinity(0))
    require(cpu in evidence['allowed_cpus'], f'CPU {cpu} unavailable to supervisor')
    evidence['network'] = check_data_ip(json.loads(capture([IP_TOOL, '-j', '-4', 'address', 'show'])))


def manifest(root, tree):
    path = root / 'redis-software.json'
    require(path.resolve(strict=True) == path and path.is_file(), f'unsafe manifest: {path}')

    def unique_object(pairs):
        result = {}
        for key, digest in pairs:
            require(key not in result, f'duplicate manifest path: {key}')
            result[key] = digest
        return result

    raw = json.loads(path.read_text(), object_pairs_hook=unique_object)
    require(isinstance(raw, dict) and raw, 'expected an absolute-path SHA-256 map')
    hashes = {}
    allowed = (tree, *[base.resolve() for base in SYSTEM_LIBS])
    for key, digest in raw.items():
        source = Path(key)
        require(source.is_absolute() and '..' not in source.parts
                and isinstance(digest, str) and re.fullmatch(r'[0-9a-fA-F]{64}', digest),
                f'invalid manifest entry: {key}')
        if not any(source.is_relative_to(base) for base in (tree, *SYSTEM_LIBS)):
            continue
        canonical = source.resolve()
        require(any(canonical.is_relative_to(base) for base in allowed),
                f'manifest path escapes staging and system libraries: {source}')
        require(hashes.setdefault(canonical, digest.lower()) == digest.lower(),
                f'conflicting manifest hashes for {canonical}')
    return hashes


def fingerprint(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@contextmanager
def verified_file(path, hashes, *, elf=False):
    expected = hashes.get(path)
    require(expected is not None, f'no SHA-256 pin for {path}')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode), f'not a regular file: {path}')
        if elf:
            header = source.read(20)
            require(header[:7] == b'\x7fELF\x02\x01\x01'
                    and header[16:18] in (b'\x02\x00', b'\x03\x00')
                    and header[18:20] == b'\x3e\x00' and info.st_mode & 0o111,
                    f'expected executable x86_64 ELF: {path}')
            source.seek(0)
        digest = hashlib.sha256()
        for block in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(block)
        require(fingerprint(os.fstat(fd)) == fingerprint(info),
                f'file changed while hashing: {path}')
        require(digest.hexdigest() == expected, f'SHA-256 mismatch for {path}: {digest.hexdigest()}')
        yield fd, info


def file_evidence(path, info, digest):
    return dict(path=str(path), device=[os.major(info.st_dev), os.minor(info.st_dev)],
                inode=info.st_ino, size=info.st_size, sha256=digest)


def loader_paths(trace):
    paths = set()
    for line in trace.splitlines():
        line = line.strip()
        if line.startswith('linux-vdso.so.1 '):
            continue
        target, marker, _ = line.rpartition(' (0x')
        path = Path(target.partition(' => ')[2] if ' => ' in target else target)
        require(marker and path.is_absolute(), f'unresolved loader dependency: {line}')
        paths.add(path.resolve(strict=True))
    require(paths, 'no dynamic loader dependencies reported')
    return paths


def library_dirs(tree):
    directories = []
    for suffix in STAGED_LIBS:
        path = tree / suffix
        if path.exists():
            resolved = path.resolve(strict=True)
            require(resolved.is_dir() and resolved.is_relative_to(tree),
                    f'unsafe staged library directory: {path}')
            if resolved not in directories:
                directories.append(resolved)
    return ':'.join(map(str, directories))


def check_software(exec_path, fd, ld_path, hashes, evidence):
    env = dict(EXEC_ENV)
    if ld_path:
        env['LD_LIBRARY_PATH'] = ld_path
    evidence['loader_trace'] = capture([exec_path], dict(env, LD_TRACE_LOADED_OBJECTS='1'), (fd,))
    dependencies = {}
    evidence['expected_dependencies'] = []
    for path in sorted(loader_paths(evidence['loader_trace'])):
        with verified_file(path, hashes) as (_, info):
            dependencies[path] = fingerprint(info)
            evidence['expected_dependencies'].append(file_evidence(path, info, hashes[path]))
    evidence['version'] = capture([exec_path, '--version'], env, (fd,)).strip()
    require(re.match(r'Redis server v=7\.\d+\.\d+(?:\s|$)', evidence['version']),
            f'expected staged Redis 7, got {evidence["version"]!r}')
    return dependencies


def redis_options(folder, args):
    return ['--bind', IP, '--port', str(args.port), '--protected-mode', 'no',
            '--save', '', '--appendonly', 'no', '--cluster-enabled', 'no',
            '--daemonize', 'no', '--supervised', 'no', '--dir', str(folder),
            '--io-threads', str(args.threads), '--io-threads-do-reads', 'no',
            '--set-proc-title', 'no']


def mapped_files(maps):
    mapped = set()
    for line in maps.splitlines():
        fields = line.split(maxsplit=5)
        inode = int(fields[4])
        if inode:
            require(len(fields) == 6 and fields[5].startswith('/')
                    and not fields[5].endswith(' (deleted)'), f'unverifiable mapping: {line}')
            device = tuple(int(part, 16) for part in fields[3].split(':'))
            mapped.add((Path(fields[5]), device, inode))
    return mapped


def listening_sockets(proc):
    inodes = set()
    for fd in (proc / 'fd').iterdir():
        try:
            target = os.readlink(fd)
        except FileNotFoundError:
            continue
        if match := re.fullmatch(r'socket:\[(\d+)\]', target):
            inodes.add(match[1])
    sockets = []
    for table in ('tcp', 'tcp6'):
        try:
            lines = (proc / 'net' / table).read_text().splitlines()
        except FileNotFoundError:
            if table == 'tcp6':
                continue
            raise
        for line in lines[1:]:
            fields = line.split()
            if fields[3] == '0A' and fields[9] in inodes:
                sockets.append(dict(table=table, address=fields[1], inode=fields[9]))
    return sockets


def verify_process(pid, elf, elf_info, argv, settings, hashes, dependencies, evidence):
    proc = PROC / str(pid)
    evidence['observed'] = timestamps()
    process_stat = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
    evidence.update(pid=pid, start_ticks=int(process_stat[19]), pgid=int(process_stat[2]),
                    sid=int(process_stat[3]), executable=os.readlink(proc / 'exe'))
    require(evidence['pgid'] == evidence['sid'] == pid, 'child lost its owned process group')
    require(evidence['executable'] == str(elf)
            and fingerprint((proc / 'exe').stat()) == fingerprint(elf_info),
            'executed ELF differs from verified file')
    evidence['argv'] = os.fsdecode((proc / 'cmdline').read_bytes()).split('\0')[:-1]
    require(evidence['argv'] == argv, 'child argv differs from exact Redis argv')
    evidence['thread_affinity'] = {
        task.name: sorted(os.sched_getaffinity(int(task.name)))
        for task in sorted((proc / 'task').iterdir())
    }
    cpu = settings['cpu']
    require(str(pid) in evidence['thread_affinity']
            and all(mask == [cpu] for mask in evidence['thread_affinity'].values()),
            f'child thread affinity differs from CPU {cpu}')
    sockets = evidence['listeners'] = listening_sockets(proc)
    address = f'{int.from_bytes(bytes(map(int, IP.split("."))), "little"):08X}:{settings["port"]:04X}'
    require([(item['table'], item['address']) for item in sockets] == [('tcp', address)],
            f'expected sole Redis listener at {IP}:{settings["port"]}, got {sockets}')
    maps = (proc / 'maps').read_text()
    evidence['maps'] = maps
    evidence['files'] = []
    observed = set()
    expected = dict(dependencies)
    expected[elf] = fingerprint(elf_info)
    for raw, device, inode in sorted(mapped_files(maps)):
        path = raw.resolve(strict=True)
        if path in expected:
            # Tie every observed mapping to the exact object hashed at preflight.
            info = path.stat()
            require(fingerprint(info) == expected[path], f'preflight file changed: {path}')
            record = file_evidence(path, info, hashes[path])
        else:
            # A lazy dependency is acceptable only if it was independently pinned.
            with verified_file(path, hashes) as (_, info):
                record = file_evidence(path, info, hashes[path])
        require(record['device'] == list(device) and record['inode'] == inode,
                f'mapped inode differs from verified file: {raw}')
        evidence['files'].append(record)
        observed.add(path)
    require(expected.keys() <= observed, f'missing live mappings: {sorted(expected.keys() - observed)}')


def exited(child):
    # Keep the PID reserved until group signaling is complete.
    return os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def cleanup(child, evidence):
    def send(sig):
        try:
            os.killpg(child.pid, sig)
        except ProcessLookupError:
            return
        evidence['signals'].append(sig.name)

    evidence['signals'] = []
    send(signal.SIGTERM)
    deadline = time.monotonic() + TERM_GRACE
    while not exited(child) and time.monotonic() < deadline:
        time.sleep(POLL)
    evidence['term_timed_out'] = not exited(child)
    # Sweep surviving group members while the unreaped leader still reserves the ID.
    send(signal.SIGKILL)
    return child.wait(timeout=KILL_GRACE)


def supervise(child, folder, log, state, argv, elf, elf_info, hashes, dependencies,
              started, stop_signal):
    deadline = started + state['settings']['seconds']
    next_update = started
    seen_ready = False
    with log.open('rb') as output:
        while True:
            now = time.monotonic()
            if exited(child):
                raise EpochError('Redis exited before a stop request')
            if stop_signal:
                raise EpochError(f'supervisor received {stop_signal[0]}')
            if now >= deadline or time.time() + CLEANUP_BUDGET >= CUTOFF:
                state['reason'] = 'watchdog'
                raise EpochError('epoch watchdog expired')
            if (folder / 'stop').exists():
                require(seen_ready, 'stop requested before verified readiness')
                return
            if not seen_ready:
                startup_deadline = min(deadline, started + STARTUP)
                while time.monotonic() < startup_deadline and (line := output.readline(32768)):
                    if REDIS_READY.search(line):
                        break
                else:
                    line = b''
                if line:
                    state['process'] = {}
                    verify_process(child.pid, elf, elf_info, argv, state['settings'],
                                   hashes, dependencies, state['process'])
                    require(not exited(child), 'Redis exited during verification')
                    require(time.monotonic() < startup_deadline, 'Redis verification timed out')
                    dump(folder / 'process.json', state['process'])
                    state.update(phase='ready', ready=timestamps(), process='process.json')
                    seen_ready = True
                    next_update = now
                else:
                    require(now < started + STARTUP, 'Redis readiness timed out')
            if now >= next_update:
                state['updated'] = timestamps()
                dump(folder / 'state.json', state)
                next_update = now + 1
            time.sleep(POLL)


def run_epoch(root, args, stop_signal):
    folder = owned_epoch(root, args.epoch)
    options = redis_options(folder, args)
    state = dict(epoch=args.epoch, uid=os.geteuid(), phase='preflight', started=timestamps(),
                 settings=dict(bind=IP, port=args.port, seconds=args.seconds, cpu=args.cpu,
                               io_threads=args.threads, options=options),
                 reason=None, returncode=None, pid=None, host={}, software={},
                 cleanup={}, errors=[])
    child = None
    try:
        dump(folder / 'state.json', state)
        check_host(args.cpu, args.seconds, state['host'])
        tree = root / 'redis-bin'
        require(tree.resolve(strict=True) == tree and tree.is_dir(), f'unsafe staging tree: {tree}')
        elf = (tree / 'usr/bin/redis-server').resolve(strict=True)
        require(elf.is_relative_to(tree), f'Redis executable escapes staging tree: {elf}')
        hashes = manifest(root, tree)
        ld_path = library_dirs(tree)
        with verified_file(elf, hashes, elf=True) as (fd, info):
            state['software']['elf'] = file_evidence(elf, info, hashes[elf])
            state['software']['library_path'] = ld_path
            exec_path = f'/proc/self/fd/{fd}'
            dependencies = check_software(exec_path, fd, ld_path, hashes, state['software'])
            require(not stop_signal and not (folder / 'stop').exists(), 'stop requested before launch')
            check_time(args.seconds)
            redis_argv = [exec_path, *options]
            loader_env = [ENV, f'LD_LIBRARY_PATH={ld_path}'] if ld_path else []
            argv = [TASKSET, '-c', str(args.cpu), *loader_env, *redis_argv]
            state.update(phase='starting', argv=argv)
            log = folder / 'service.log'
            with log.open('xb') as output:
                started = time.monotonic()
                check_time(args.seconds)
                child = subprocess.Popen(argv, cwd=folder, env=EXEC_ENV, pass_fds=(fd,),
                                         stdin=subprocess.DEVNULL, stdout=output,
                                         stderr=subprocess.STDOUT, start_new_session=True)
            state.update(pid=child.pid, launched=timestamps())
            supervise(child, folder, log, state, redis_argv, elf, info, hashes,
                      dependencies, started, stop_signal)
            state['reason'] = 'requested'
    except Exception as error:
        state['reason'] = state['reason'] or 'error'
        state['errors'].append(f'{type(error).__name__}: {error}')
    finally:
        if child is not None:
            try:
                state['returncode'] = cleanup(child, state['cleanup'])
                if state['cleanup']['term_timed_out']:
                    state['errors'].append('Redis did not exit within the TERM grace period')
                if state['returncode'] != 0:
                    state['errors'].append(f'Redis exited {state["returncode"]}')
            except Exception as error:
                state['errors'].append(f'cleanup {type(error).__name__}: {error}')
        state.update(phase='finished', finished=timestamps())
        state['updated'] = state['finished']
        dump(folder / 'receipt.json', state)
        dump(folder / 'state.json', state)
    if state['errors']:
        print(f'{folder}: {"; ".join(state["errors"])}', file=sys.stderr)
    return int(state['reason'] != 'requested' or bool(state['errors']))


def main():
    args = parse_args()
    stop_signal = []

    def stop(signum, _frame):
        if not stop_signal:
            stop_signal.append(signal.Signals(signum).name)

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, stop)
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    try:
        require(os.getuid() != 0 and os.geteuid() != 0, 'run as an ordinary user')
        return run_epoch(ROOT, args, stop_signal)
    except (EpochError, OSError) as error:
        print(f'{args.epoch}: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())

#!/usr/bin/env python3
"""Run beside the pinned host_service.py on amd114 as root on CPU 0.

Use ID SECONDS (2..30). Collect followup/ias/ID, including guest.log and any
extracted work.csv. Stop with the attempt's STOP sentinel or a signal.
Host monotonic intervals and guest clock readings have independent origins.
"""

import argparse
from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import signal
import stat
import subprocess
import sys
import time
import types

HOST_SHA = 'b6f10224b4ed07795e8b077e7c009f1b46aaef3c3c9b7315b0e5759bb8c2fdc2'
WORKER = 'followup/verified_compress_stream'
GUEST_IP = '10.10.1.3'
CONTROL_PORT = 46
CONFIG = f"""host_addr {GUEST_IP}
host_netmask 255.255.255.0
host_gateway 10.10.1.2
runtime_kthreads 1
runtime_spinning_kthreads 0
runtime_guaranteed_kthreads 0
runtime_priority be
runtime_quantum_us 0
enable_directpath qs
"""
IAS_ARGS = ['ias', 'nobw', 'noht', 'no_hw_qdel', 'numanode', '-1', '2,3,4',
            'nicpci', '0000:41:00.0']
ZLIB = re.compile(r'/(?:usr/)?lib/x86_64-linux-gnu/libz\.so\.1(?:\.[0-9]+)*')
ZLIB_NAME = re.compile(r'libz\.so(?:\.[0-9]+)*')
CSV_HEADER = 'monotonic_ns,thread_cpu_ns,units,verified_bytes,compressed_bytes'
CSV_ROW = re.compile(b','.join([rb'(0|[1-9][0-9]{0,19})'] * 5))
SUMMARY = re.compile(rb'verified_compress version=1 zlibVersion=([0-9][\w.-]*) '
                     rb'completed_units=(0|[1-9][0-9]{0,19})')
NSEC = 1_000_000_000
POLL = 0.05
STARTUP = 7
CLEANUP = 5  # host_service.terminate: <=3 s TERM grace, then KILL and <=2 s wait.
LOG_LIMIT = 512 * 1024
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def regular_bytes(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(fd)
        require(stat.S_ISREG(before.st_mode), f'expected a regular file: {path}')
        data = stream.read(limit + 1)
        after = os.fstat(fd)
        require(len(data) <= limit, f'oversized file: {path}')
        require((before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                == (after.st_size, after.st_mtime_ns, after.st_ctime_ns),
                f'file changed while reading: {path}')
    return data


def require(condition, message):
    if not condition:
        raise ValueError(message)


def load_host(script):
    """Execute the exact bytes checked here, independent of sys.path or pycache."""
    folder = script.resolve(strict=True).parent
    path = folder / 'host_service.py'
    if not os.path.lexists(path) and (folder.name, folder.parent.name) == ('ias', 'follow-up'):
        path = folder.parent / 'burst' / 'host_service.py'
        require(path.resolve(strict=True) == path, 'unexpected repository helper location')
    source = regular_bytes(path, 64 * 1024)
    require(hashlib.sha256(source).hexdigest() == HOST_SHA, 'host_service.py SHA-256 mismatch')
    host = types.ModuleType('_ias_pinned_host_service')
    host.__file__ = str(path)
    exec(compile(source, str(path), 'exec'), host.__dict__)
    return host


def arguments(argv):
    parser = argparse.ArgumentParser(usage='%(prog)s ID SECONDS (2..30)')
    parser.add_argument('id')
    parser.add_argument('seconds')
    args = parser.parse_args(argv)
    if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,75}', args.id)
            or not re.fullmatch(r'[2-9]|[12][0-9]|30', args.seconds)):
        parser.error('expected an alphanumeric run ID with optional _ or -, and seconds in 2..30')
    return args.id, int(args.seconds)


def monotonic():
    return time.monotonic_ns()


def launch_window(host, seconds):
    now = time.time()
    require(now < host.LAUNCH_AT and now + seconds + STARTUP + CLEANUP < host.STOP_AT,
            'outside authorized launch window')
    return now


def guard_host(host, seconds):
    require(os.geteuid() == 0, 'the supervisor requires root')
    require(host.read(host.PROC / 'sys/kernel/random/boot_id').strip() == host.BOOT,
            'wrong server boot')
    require(os.sched_getaffinity(0) == {0}, 'the supervisor requires exactly CPU 0')
    launch_window(host, seconds)


@contextmanager
def fresh_attempt(root, run_id):
    base = root / 'followup'
    require(base.resolve(strict=True) == base, 'unexpected staging directory')
    with ExitStack() as stack:
        def directory(path, parent=None):
            fd = os.open(path, DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        parent = directory(base)
        created = False
        try:
            os.mkdir('ias', 0o700, dir_fd=parent)
            created = True
        except FileExistsError:
            pass
        ias = directory('ias', parent)
        ias_stat = os.fstat(ias)
        require(ias_stat.st_uid == os.geteuid() and ias_stat.st_mode & 0o022 == 0,
                'ias must be a supervisor-owned directory')
        if created:
            os.fchmod(ias, 0o755)
        else:
            require(ias_stat.st_mode & 0o001, 'existing ias directory must be traversable by guest')
        try:
            fcntl.flock(ias, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError('the best-effort guest slot is busy') from exc
        os.mkdir(run_id, 0o711, dir_fd=ias)
        attempt = directory(run_id, ias)
        os.fchmod(attempt, 0o711)
        folder = base / 'ias' / run_id
        yield folder, attempt


def manifest(path):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), f'duplicate manifest paths: {path}')
        return result

    data = regular_bytes(path, 128 * 1024)
    record = json.loads(data, object_pairs_hook=unique)
    require(isinstance(record, dict), f'expected a path-to-SHA-256 object: {path}')
    return record, dict(path=str(path), sha256=hashlib.sha256(data).hexdigest())


def identity(record):
    return tuple(record['device']), record['inode']


def software(host):
    root = host.ROOT
    base = root / 'followup'
    staged, primary = manifest(base / 'software.json')
    extra, supplemental = manifest(base / 'ias-software.json')
    image = root / WORKER
    zlib_pins = set(extra) - {str(image)}
    require(str(image) in extra and zlib_pins and all(ZLIB.fullmatch(p) for p in zlib_pins),
            'ias-software.json requires only the new worker and distro libz.so.1 pins')
    require(all(path not in staged or digest == staged[path] for path, digest in extra.items()),
            'ias-software.json conflicts with an original pin')
    staged.update(extra)

    checked = {}
    for name, path in {'worker': image,
                       'runtime': root / host.RUNTIME}.items():
        require(path.resolve(strict=True) == path, f'unexpected staged path: {path}')
        record = host.file_identity(path)
        require(record['sha256'] == host.staged_digest(staged, path), f'staged SHA mismatch: {path}')
        checked[name] = dict(path=str(path), **record)
    aliases = set()
    for name in sorted(zlib_pins):
        path = Path(name)
        resolved = path.resolve(strict=True)
        require(ZLIB.fullmatch(str(resolved)), f'zlib pin escapes distro path: {path}')
        record = host.file_identity(path)
        info = resolved.stat()
        require(path.resolve(strict=True) == resolved and identity(record) ==
                ((os.major(info.st_dev), os.minor(info.st_dev)), info.st_ino),
                f'zlib alias changed: {path}')
        require(record['sha256'] == host.staged_digest(staged, path),
                f'pinned zlib SHA mismatch: {path}')
        prior = checked.setdefault('zlib', dict(path=str(resolved), **record))
        require(identity(prior) == identity(record) and prior['sha256'] == record['sha256'],
                'manifest must pin one distro zlib backing file')
        aliases.update((name, str(resolved)))
    checked['zlib']['aliases'] = sorted(aliases)

    install = root / 'baseline/install'
    for name, path in {'interpreter': install / 'bin/ld.so',
                       'glibc': install / 'lib/libc.so.6'}.items():
        require(path.resolve(strict=True).is_relative_to(install),
                f'loader or libc outside baseline install: {path}')
        checked[name] = dict(path=str(path), **host.file_identity(path))
    return staged, dict(manifests=[primary, supplemental], files=checked)


def proc_stat(host, proc):
    # The command in parentheses can contain blanks and parentheses.
    pid, sep, remainder = host.read(proc / 'stat').partition(' (')
    require(sep and ') ' in remainder, f'invalid proc stat: {proc}')
    fields = remainder.rsplit(') ', 1)[1].split()
    require(len(fields) >= 37 and int(pid) == int(proc.name), f'invalid proc stat: {proc}')
    return dict(pid=int(pid), state=fields[0], ppid=int(fields[1]), pgrp=int(fields[2]),
                session=int(fields[3]), start_ticks=int(fields[19]), cpu=int(fields[36]),
                user_ticks=int(fields[11]), system_ticks=int(fields[12]))


def proc_argv(host, proc):
    return host.read(proc / 'cmdline').rstrip('\0').split('\0')


def scheduler(host, phase):
    require(phase['boot'] == host.BOOT and 'ksched' in phase['modules'],
            'wrong Junction host phase or missing ksched')
    require(not any(addr.get('local') == GUEST_IP for dev in phase['ipv4']
                    for addr in dev.get('addr_info', [])), 'guest IP is held by the host')
    proc = host.PROC / str(phase['iokernel']['pid'])
    info = proc_stat(host, proc)
    argv = proc_argv(host, proc)
    require(argv == [str(host.ROOT / host.IOKERNEL), *IAS_ARGS], 'wrong live IAS scheduler argv')
    threads = {}
    for task in sorted((proc / 'task').iterdir()):
        cpus = sorted(os.sched_getaffinity(int(task.name)))
        require(cpus == ([3] if task.name == proc.name else [2]), 'wrong IAS thread affinity')
        threads[task.name] = cpus
    require(proc.name in threads and len(threads) >= 2, 'missing IAS polling or control thread')
    require(proc_stat(host, proc)['start_ticks'] == info['start_ticks']
            and os.readlink(proc / 'exe') == phase['iokernel']['path'],
            'IAS scheduler changed during admission')
    return dict(**info, argv=argv, affinities=threads, app_cpu=4)


def check_slot(host):
    # The directory lock serializes supervisors. Also reject a surviving pinned
    # runtime on this slot if its supervisor was forcibly killed.
    runtime = str(host.ROOT / host.RUNTIME)
    for proc in host.PROC.glob('[0-9]*'):
        try:
            argv = proc_argv(host, proc)
            if (argv[0] != runtime and str(host.ROOT / WORKER) not in argv
                    and str(host.ROOT / 'followup/verified_compress') not in argv):
                continue
        except FileNotFoundError:
            continue
        options = argv[:argv.index('--')] if '--' in argv else argv
        port_split = any(option == '--port' and following == str(CONTROL_PORT)
                         for option, following in zip(options, options[1:]))
        require(f'--port={CONTROL_PORT}' not in options and not port_split,
                'an existing Junction runtime occupies the best-effort control slot')


def launch_spec(host, folder, seconds, user):
    root = host.ROOT
    install = root / 'baseline/install'
    base = root / 'followup'
    argv = [str(root / host.RUNTIME), str(folder / 'runtime.config'),
            f'--interpreter_path={install}/bin/ld.so', f'--glibc_path={install}/lib/',
            f'--ld_path={base}/deps/usr/lib/x86_64-linux-gnu',
            f'--uid={user.pw_uid}', f'--gid={user.pw_gid}', f'--port={CONTROL_PORT}',
            '--', str(root / WORKER), str(seconds), '-']
    env = dict(PATH='/usr/sbin:/usr/bin:/sbin:/bin', LANG='C', DROP_PRIV_UID=str(user.pw_uid))
    # The pinned runtime applies setgid(uid) to the host process and --gid
    # supplies the account's real primary GID to the guest.
    return argv, env


class SamplePending(Exception):
    """The registered runtime may still be loading its guest."""


class SampleExit(Exception):
    """An ordinary exit interrupted sampling, with its observation source."""


def verify_maps(host, proc, maps, files, previous=None):
    try:
        rows = host.guest_map_rows(maps)
    except ValueError as exc:
        if previous is None and str(exc).endswith('expected reservation is absent'):
            raise SamplePending(str(exc)) from exc
        raise
    found = {}
    for row in rows:
        fields = row.split(maxsplit=5)
        if len(fields) != 6:
            continue
        span, perms, _, dev, inode, mapped_path = fields
        if 'x' not in perms or inode == '0' or not mapped_path.startswith('/'):
            continue
        mapped_id = (tuple(int(n, 16) for n in dev.split(':')), int(inode))
        require(mapped_id != identity(files['runtime']), 'host runtime inside guest reservation')
        name = Path(mapped_path.removesuffix(' (deleted)')).name
        if name in (Path(WORKER).name, 'verified_compress'):
            key = 'worker'
        elif ZLIB_NAME.fullmatch(name):
            key = 'zlib'
        else:
            continue
        expected = files[key]
        require(mapped_id == identity(expected), f'wrong guest {key} backing inode: {mapped_path}')
        paths = expected['aliases'] if key == 'zlib' else [expected['path']]
        require(mapped_path in paths, f'unexpected guest {key} mapping path: {mapped_path}')
        if previous and previous.get(key, {}).get('row') == row:
            record = previous[key]
        else:
            try:
                actual = host.file_identity(proc / 'map_files' / span, mapped_id)
            except PermissionError:
                # Linux can restrict map_files access. The pathname must
                # still open the device and inode from the maps row.
                actual = host.file_identity(proc / 'root' / mapped_path.lstrip('/'), mapped_id)
            require(actual['sha256'] == expected['sha256'] and identity(actual) == mapped_id,
                    f'wrong guest {key} backing SHA or inode: {mapped_path}')
            record = dict(path=mapped_path, range=span, row=row, **actual)
        found[key] = record
    if found.keys() != {'worker', 'zlib'}:
        message = 'missing guest executable worker or zlib mapping'
        if previous is None:
            raise SamplePending(message)
        raise ValueError(message)
    return found


def registration(log):
    markers = {
        'provisioned': rb'cfg: provisioned 1 cores \(0 guaranteed, 1 burstable, 0 spinning\)',
        'priority': rb'cfg: task is best effort \(BE\)',
        'address': rb'addr:\s+' + re.escape(GUEST_IP.encode()),
        'control': rb'CPU 04\| <5> started control server on port ' + str(CONTROL_PORT).encode(),
    }
    lines = log.splitlines()
    return {key: line.decode('ascii', errors='replace') for key, pattern in markers.items()
            for line in lines if re.search(pattern + rb'\s*$', line)}


def private_output(path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    return os.fdopen(fd, 'wb')


def parse_work(data, seconds, host_span_ns):
    require(data.endswith(b'\n'), 'empty or unterminated work.csv')
    lines = data.split(b'\n')[:-1]
    require(lines[0] == CSV_HEADER.encode(), 'unexpected work.csv header')
    require(3 <= len(lines) <= seconds * 100 + 2, 'unexpected work.csv row count')
    first = None
    previous = None
    duration = seconds * NSEC
    for index, line in enumerate(lines[1:], 1):
        match = CSV_ROW.fullmatch(line)
        require(match is not None, f'malformed work.csv row {index}')
        row = tuple(int(n) for n in match.groups())
        stamp, cpu, units, verified, compressed = row
        require(max(row) < 2**64 and verified == units * 65536,
                f'invalid verified unit accounting at work.csv row {index}')
        if previous is None:
            require(row[2:] == (0, 0, 0), 'work.csv lacks zero baseline')
            first = row
        else:
            last_stamp, last_cpu, last_units, _, last_compressed = previous
            final = index == len(lines) - 1
            delta_units = units - last_units
            require(stamp > last_stamp and cpu >= last_cpu and delta_units > 0
                    and delta_units * 4096 <= compressed - last_compressed < delta_units * 65536,
                    f'invalid work.csv progression at row {index}')
            require(stamp - first[0] >= duration if final else
                    stamp - first[0] < duration and stamp - last_stamp >= 10_000_000,
                    f'invalid guest sample timing at row {index}')
        previous = row
    span = stamp - first[0]
    cpu_span = cpu - first[1]
    limit = host_span_ns + 1_000_000 + host_span_ns // 2000
    require(host_span_ns > 0 and span <= limit and 0 < cpu_span <= limit,
            'guest elapsed or thread CPU exceeds launch-through-exit bound')
    return dict(rows=len(lines) - 1, guest_sample_span_ns=span,
                guest_thread_cpu_span_ns=cpu_span, units=units,
                verified_bytes=verified, compressed_bytes=compressed,
                sha256=hashlib.sha256(data).hexdigest())


def stop_requested(folder, caught_signal):
    return caught_signal() is not None or os.path.lexists(folder / 'STOP')


def child_stat(host, child, proc, receipt):
    info = proc_stat(host, proc)
    require(info['ppid'] == os.getpid() and info['session'] == child.pid
            and info['pgrp'] == child.pid, 'unexpected child parent, session or process group')
    require(info['start_ticks'] == receipt['child']['start_ticks'], 'child start time changed')
    require(info['cpu'] == 4, 'registered worker last_cpu is outside CPU 4')
    if info['state'] in ('Z', 'X'):
        raise SampleExit('proc_stat')
    return info


def nonempty_child_read(host, child, proc, name):
    result = host.read(proc / name)
    if not result and host.child_exited(child):
        raise SampleExit('waitid')
    return result


def live_sample(host, child, proc, receipt, registered, user):
    """A successful return is bracketed by an unreaped, owned runtime."""
    child_stat(host, child, proc, receipt)
    argv = nonempty_child_read(host, child, proc, 'cmdline').rstrip('\0').split('\0')
    require(argv == receipt['argv'], 'unexpected live worker argv')
    status = nonempty_child_read(host, child, proc, 'status')
    for kind in ('Uid', 'Gid'):
        match = re.search(rf'^{kind}:[ \t]+([0-9 \t]+)$', status, flags=re.MULTILINE)
        require(match is not None and match[1].split() == [str(user.pw_uid)] * 4,
                f'Junction host {kind} did not drop as expected')

    runtime = receipt['software']['files']['runtime']
    executable = receipt.get('live_runtime')
    if executable is None:
        executable = host.check_exe(proc, Path(runtime['path']), runtime['sha256'],
                                    workspace=host.ROOT)
        require(identity(executable) == identity(runtime), 'staged runtime inode changed')
    else:
        info = (proc / 'exe').stat()
        require(identity(runtime) == ((os.major(info.st_dev), os.minor(info.st_dev)), info.st_ino),
                'live runtime executable changed')
    cpus = sorted(os.sched_getaffinity(child.pid))
    require(cpus == [4], 'registered worker affinity is outside CPU 4')
    maps = nonempty_child_read(host, child, proc, 'maps')
    mapped = verify_maps(host, proc, maps, receipt['software']['files'], receipt.get('mapped'))
    current = verify_maps(host, proc, nonempty_child_read(host, child, proc, 'maps'),
                          receipt['software']['files'], mapped)
    require(current == mapped, 'guest mappings changed')
    scheduler_proc = host.PROC / str(receipt['scheduler']['pid'])
    try:
        sched = proc_stat(host, scheduler_proc)
    except OSError as exc:
        raise ValueError('IAS scheduler disappeared during guest run') from exc
    require(sched['start_ticks'] == receipt['scheduler']['start_ticks']
            and sched['state'] != 'Z' and sched['cpu'] == 3, 'IAS scheduler changed during guest run')

    after = child_stat(host, child, proc, receipt)
    require(os.sched_getaffinity(child.pid) == {4}, 'registered worker affinity is outside CPU 4')
    if host.child_exited(child):
        raise SampleExit('waitid')
    receipt.update(mapped=mapped, live_runtime=executable, registration=registered)
    return dict(host_ns=monotonic(), worker=after, cpus=cpus, scheduler=sched)


def drain(stream, log, captured):
    """Read only immediately available bytes and bound the saved log."""
    while len(captured) <= LOG_LIMIT:
        try:
            block = os.read(stream.fileno(), min(65536, LOG_LIMIT + 1 - len(captured)))
        except BlockingIOError:
            return False
        if not block:
            return True
        captured.extend(block)
        log.write(block)
    raise ValueError('oversized guest log')


def monitor(host, child, evidence, user, log, captured, samples, receipt, caught_signal):
    proc = host.PROC / str(child.pid)
    launch = receipt['launch_host_ns']
    hard_guard = host.STOP_AT - CLEANUP
    deadline = min(launch + (receipt['seconds'] + STARTUP) * NSEC,
                   launch + int((hard_guard - receipt['launch_wall']) * NSEC))
    startup = min(deadline, launch + STARTUP * NSEC)
    while True:
        now = monotonic()
        if stop_requested(evidence, caught_signal):
            return 'requested'
        if now >= deadline or time.time() >= hard_guard:
            return 'watchdog'
        if host.child_exited(child):
            observation = 'waitid'
            break
        if receipt.get('first_verified_ready_host_ns') is None and now >= startup:
            return 'startup_timeout'
        drain(child.stdout, log, captured)
        registered = receipt.get('registration') or registration(captured)
        if len(registered) == 4:
            try:
                sample = live_sample(host, child, proc, receipt, registered, user)
            except SamplePending as exc:
                receipt['last_sample_error'] = str(exc)
            except SampleExit as exc:
                observation = str(exc)
                break
            except (ValueError, OSError) as exc:
                if isinstance(exc, (FileNotFoundError, ProcessLookupError)) and host.child_exited(child):
                    observation = 'waitid'
                    break
                receipt['last_sample_error'] = receipt['error'] = str(exc)
                return 'live_verification_failed'
            else:
                seen = sample['host_ns']
                if seen >= deadline or time.time() >= hard_guard:
                    return 'watchdog'
                if 'first_verified_ready_host_ns' not in receipt and seen >= startup:
                    return 'startup_timeout'
                receipt.pop('last_sample_error', None)
                samples.write(json.dumps(sample) + '\n')
                samples.flush()
                receipt['last_live_host_ns'] = seen
                if 'first_verified_ready_host_ns' not in receipt:
                    receipt['first_verified_ready_host_ns'] = seen
                    host.dump(evidence / 'state.json', {**receipt, 'state': 'verified_ready'})
        now = monotonic()
        limit = startup if 'mapped' not in receipt else deadline
        time.sleep(max(0, min(POLL, (limit - now) / NSEC, hard_guard - time.time())))

    seen = monotonic()
    receipt.update(exit_host_ns=seen, exit_observation=observation)
    if stop_requested(evidence, caught_signal):
        return 'requested'
    return 'child_exit' if seen < deadline and time.time() < hard_guard else 'watchdog'


def collect(evidence, captured, receipt):
    receipt['guest_log'] = dict(size=len(captured), sha256=hashlib.sha256(captured).hexdigest())
    if 'work_error' in receipt:
        return
    try:
        lines = captured.split(b'\n')
        headers = [i for i, line in enumerate(lines)
                   if b'monotonic_ns,' in line or b'units,verified_bytes,compressed_bytes' in line]
        require(len(headers) == 1 and lines[headers[0]] == CSV_HEADER.encode(),
                'missing, duplicate or malformed stdout CSV header')
        begin = headers[0]
        end = begin + 1
        while end < len(lines) - 1 and CSV_ROW.fullmatch(lines[end]):
            end += 1
        require(not any(re.match(rb'\s*[+-]?\d+(?:\s*,|\s*$)', line)
                        or re.search(rb',[+-]?\d+,[+-]?\d+(?:,|\r?$)', line)
                        for line in lines[:begin] + lines[end:]),
                'malformed, interrupted or extra stdout CSV rows')
        data = b'\n'.join(lines[begin:end]) + b'\n'
        with private_output(evidence / 'work.csv') as stream:
            stream.write(data)
        receipt['output'] = dict(size=len(data), sha256=hashlib.sha256(data).hexdigest())
        work = parse_work(data, receipt['seconds'], receipt.get('host_span_ns', 0))
        summaries = [i for i, line in enumerate(lines) if b'verified_compress version' in line]
        require(len(summaries) == 1 and end <= summaries[0] < len(lines) - 1,
                'missing or malformed worker completion summary')
        summary = SUMMARY.fullmatch(lines[summaries[0]])
        require(summary is not None, 'missing or malformed worker completion summary')
        require(int(summary[2]) == work['units'], 'worker summary disagrees with work.csv')
        receipt['work'] = dict(**work, zlib_version=summary[1].decode('ascii'))
    except (OSError, ValueError) as exc:
        receipt['work_error'] = str(exc)


def supervise(host, folder, user, log, samples, receipt, caught_signal, evidence):
    child = None
    captured = bytearray()
    try:
        receipt['reason'] = 'spawn_failure'
        require(folder.resolve(strict=True) == folder and folder.samefile(evidence),
                'attempt path changed before spawn')
        require(not stop_requested(evidence, caught_signal), 'stopped before spawn')
        receipt['launch_wall'] = launch_window(host, receipt['seconds'])
        receipt['launch_host_ns'] = monotonic()
        child = subprocess.Popen(receipt['argv'], env=receipt['env'], cwd=host.ROOT,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, start_new_session=True)
        receipt['reason'] = 'supervisor_error'
        os.set_blocking(child.stdout.fileno(), False)
        receipt['child'] = dict(pid=child.pid)
        receipt['child'].update(proc_stat(host, host.PROC / str(child.pid)))
        host.dump(evidence / 'state.json',
                  {**receipt, 'state': 'running'})
        receipt['reason'] = monitor(host, child, evidence, user, log, captured, samples,
                                    receipt, caught_signal)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        receipt['error'] = str(exc)
    finally:
        if child is not None:
            try:
                # Verify Popen's child still belongs to us without reaping it.
                # Its reserved PID and start_new_session anchor the only group
                # we signal, including when the leader is already a zombie.
                if host.child_exited(child) and 'exit_host_ns' not in receipt:
                    receipt.update(exit_host_ns=monotonic(), exit_observation='waitid')
                host.terminate(child)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                receipt['cleanup_error'] = str(exc)
            finally:
                finished = monotonic()
                if 'exit_host_ns' not in receipt and child.returncode is not None:
                    receipt.update(exit_host_ns=finished, exit_observation='owned_reap')
                receipt.update(cleanup_finished_host_ns=finished, returncode=child.returncode)
            if 'exit_host_ns' in receipt:
                receipt['host_span_ns'] = receipt['exit_host_ns'] - receipt['launch_host_ns']
            try:
                require(drain(child.stdout, log, captured), 'guest output pipe did not reach EOF')
            except (OSError, ValueError) as exc:
                receipt['work_error'] = str(exc)
            finally:
                child.stdout.close()
                log.flush()
            collect(evidence, captured, receipt)
    if receipt.get('reason') == 'child_exit' and 'error' not in receipt:
        if receipt['returncode'] != 0:
            receipt['error'] = f"Junction exit status {receipt['returncode']}"
        elif 'first_verified_ready_host_ns' not in receipt:
            receipt['error'] = 'child exited before guest identity and registration were verified'
        elif 'work' not in receipt or 'work_error' in receipt:
            receipt['error'] = 'missing verified completed work'
    receipt['signal'] = caught_signal()
    # Preserve diagnostics and structurally validated CSV on bad exits, but
    # only the complete, live-verified result can be credited to the trial.
    receipt['ok'] = (receipt['reason'] == 'child_exit' and 'error' not in receipt
                     and 'cleanup_error' not in receipt and receipt['signal'] is None)


def evidence_directory(attempt):
    # The pathname for Junction is absolute. Anchor supervisor evidence to
    # the open directory so its output does not follow a renamed ancestor.
    return Path('/proc/self/fd') / str(attempt)


def run(host, run_id, seconds, caught_signal):
    guard_host(host, seconds)
    with fresh_attempt(host.ROOT, run_id) as (folder, attempt):
        evidence = evidence_directory(attempt)
        receipt = dict(id=run_id, seconds=seconds, boot=host.BOOT, folder=str(folder),
                       host_service_sha256=HOST_SHA, reason='admission_failure', ok=False)
        host.dump(evidence / 'state.json', {**receipt, 'state': 'admitting'})
        try:
            with private_output(evidence / 'guest.log') as log:
                staged, receipt['software'] = software(host)
                phase = host.host_phase('junction', staged, host.ROOT, host.PROC, host.MODULES)
                receipt['phase'] = phase
                receipt['scheduler'] = scheduler(host, phase)
                check_slot(host)
                user = pwd.getpwnam('jahnke')
                require(user.pw_uid > 0 and user.pw_gid > 0, 'invalid guest UID or GID')
                with (evidence / 'runtime.config').open('x', encoding='ascii') as config:
                    config.write(CONFIG)
                receipt['runtime_config_sha256'] = hashlib.sha256(CONFIG.encode()).hexdigest()
                receipt['argv'], receipt['env'] = launch_spec(host, folder, seconds, user)
                host.dump(evidence / 'state.json', {**receipt, 'state': 'armed'})
                with (evidence / 'samples.jsonl').open('x', encoding='ascii') as samples:
                    supervise(host, folder, user, log, samples, receipt, caught_signal, evidence)
        except (OSError, ValueError, KeyError) as exc:
            receipt['error'] = str(exc)
            receipt['ok'] = False
        finally:
            receipt['state'] = 'finished'
            host.dump(evidence / 'receipt.json', receipt)
            host.dump(evidence / 'state.json', receipt)
        return receipt


def main(argv=None):
    run_id, seconds = arguments(argv)
    caught = None

    def stop(signum, _frame):
        nonlocal caught
        caught = signum

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)
    try:
        host = load_host(Path(__file__))
        result = run(host, run_id, seconds, lambda: caught)
    except (OSError, ValueError, KeyError) as exc:
        print(f'guest_worker: {exc}', file=sys.stderr)
        return 1
    print(f"{result['folder']}/receipt.json", file=sys.stderr)
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    sys.exit(main())

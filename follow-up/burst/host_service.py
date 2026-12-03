"""Bound one Memcached service and verify the host phase and live mappings."""
import argparse
import datetime
import hashlib
import json
import os
import pwd
import re
import signal
import stat
import sys
import subprocess
import tempfile
import time
from pathlib import Path

ROOT = Path('/users/jahnke/junction-dec02-stretch-329924/server')
BOOT = '55c9e9ad-ad82-4822-b0e4-807c6e312591'
NIC = 'enp65s0f0np0'
IP = '10.10.1.1'
PROC = Path('/proc')
MODULES = Path('/sys/module')
LAUNCH_AT = datetime.datetime.fromisoformat('2026-12-03T07:15:00-05:00').timestamp()
STOP_AT = datetime.datetime.fromisoformat('2026-12-03T07:30:00-05:00').timestamp()
MEMCACHED = 'service-bin/usr/bin/memcached'
RUNTIME = 'baseline/build/junction/junction_run'
IOKERNEL = 'baseline/lib/caladan/iokerneld'
# Pinned Junction 306b7d1: CreateFirstProcess uses the first 64 GiB
# MemoryMap reservation below kVirtualAreaMax (kernel/mm.{cc,h}, limits.h).
GUEST_END = 0x500000000000
GUEST_START = GUEST_END - (1 << 36)


def output(argv):
    try:
        r = subprocess.run(argv, text=True, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, timeout=6)
        return dict(argv=argv, exit=r.returncode, output=r.stdout)
    except (OSError, subprocess.SubprocessError) as exc:
        return dict(argv=argv, error=str(exc))


def dump(path, data):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as f:
        pending = Path(f.name)
        # Evidence is collected through sudo on the controller.
        try:
            json.dump(data, f, indent=2)
            f.write('\n')
            f.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def regular(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f'expected a regular file: {path}')
        return os.fdopen(fd, 'rb')
    except BaseException:
        os.close(fd)
        raise


def read(path):
    with regular(path) as f:
        return f.read().decode(errors='replace')


def observe(path):
    try:
        return read(path)
    except OSError as exc:
        return str(exc)


def file_identity(path, expected_mapping=None):
    with regular(path) as f:
        info = os.fstat(f.fileno())
        device = (os.major(info.st_dev), os.minor(info.st_dev))
        mapping = (device, info.st_ino)
        if expected_mapping is not None and mapping != expected_mapping:
            raise ValueError(f'backing file device/inode changed: {path}')
        digest = hashlib.file_digest(f, 'sha256').hexdigest()
        after = os.fstat(f.fileno())
        if (info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (
                after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError(f'backing file changed while hashing: {path}')
    return dict(sha256=digest, device=list(device), inode=info.st_ino)


def staged_digest(manifest, path):
    digest = manifest.get(str(path))
    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
        raise ValueError(f'missing staged SHA-256: {path}')
    return digest


def check_exe(proc, path, digest, *, workspace=None):
    resolved = path.resolve(strict=True)
    if workspace is not None and not resolved.is_relative_to(workspace):
        raise ValueError(f'{path} resolves outside server root {workspace}: {resolved}')
    link = os.readlink(proc / 'exe')
    if link != str(resolved):
        raise ValueError(f'{proc}/exe is {link}, expected {path}')
    actual = file_identity(proc / 'exe')
    expected = resolved.stat()
    if (actual['sha256'] != digest or actual['inode'] != expected.st_ino
            or actual['device'] != [os.major(expected.st_dev), os.minor(expected.st_dev)]
            or os.readlink(proc / 'exe') != link):
        raise ValueError(f'executable identity mismatch: {proc}/exe')
    return dict(path=link, **actual)


def host_phase(stack, manifest, root=ROOT, proc_root=PROC, modules=MODULES):
    boot = read(proc_root / 'sys/kernel/random/boot_id').strip()
    if boot != BOOT:
        raise ValueError(f'wrong server boot: {boot}')
    addresses = output(['ip', '-j', '-4', 'address', 'show'])
    if addresses.get('exit') != 0:
        raise ValueError(f'cannot inspect server IPv4 placement: {addresses}')
    devices = json.loads(addresses['output'])
    if not isinstance(devices, list) or not devices:
        raise ValueError('missing server IPv4 interface inventory')
    holders = [dev['ifname'] for dev in devices for addr in dev.get('addr_info', [])
               if addr.get('family') == 'inet' and addr.get('local') == IP]
    if not modules.is_dir():
        raise ValueError('cannot inspect loaded modules')
    loaded = [name for name in ('ksched', 'fake_idle') if (modules / name).exists()]
    expected_io = root / IOKERNEL
    workspace = root.resolve()
    owned = []
    for proc in proc_root.glob('[0-9]*'):
        try:
            link = os.readlink(proc / 'exe')
        except (FileNotFoundError, PermissionError):
            # Processes can exit during enumeration, including after detaching the exe.
            link = ''
        try:
            argv0 = read(proc / 'cmdline').split('\0', 1)[0]
            # Find candidates from both the live exe and invocation. Junction
            # admission verifies the exact executable below.
            argv_path = Path(argv0)
            if argv_path.name == 'iokerneld' and not argv_path.is_absolute():
                argv0 = str((proc / 'cwd' / argv_path).resolve(strict=True))
        except (FileNotFoundError, PermissionError):
            argv0 = ''
        for candidate in (link.removesuffix(' (deleted)'), argv0):
            path = Path(candidate)
            if path.name == 'iokerneld' and (path.is_relative_to(root)
                                             or path.is_relative_to(workspace)):
                owned.append(proc)
                break
    if stack == 'linux':
        if holders != [NIC] or loaded or owned:
            raise ValueError(f'wrong Linux phase: data IPv4 on {holders}, '
                             f'modules {loaded}, workspace iokernels {owned}')
        io = None
    else:
        if holders or len(owned) != 1:
            raise ValueError(f'wrong Junction phase: data IPv4 on {holders}, '
                             f'workspace iokernels {owned}')
        proc = owned[0]
        digest = staged_digest(manifest, expected_io)
        io = dict(pid=int(proc.name), **check_exe(proc, expected_io, digest, workspace=workspace))
    return dict(boot=boot, ipv4=devices, modules=loaded, iokernel=io)


def mapping_file(proc, span, path, expected):
    try:
        return file_identity(proc / 'map_files' / span, expected)
    except (OSError, ValueError):
        # map_files can require extra host capabilities. Verify the opened
        # path is the mapped inode even when the namespace name is an alias.
        if path.endswith(' (deleted)'):
            raise ValueError(f'mapped inode has no current pathname: {path}')
        return file_identity(proc / 'root' / path.lstrip('/'), expected)


def guest_map_rows(maps):
    scoped = []
    boundary = GUEST_START
    reservation = False
    for line in maps.splitlines():
        span, perms, offset, dev, inode, *path = line.split(maxsplit=5)
        start, end = (int(address, 16) for address in span.split('-'))
        if end <= GUEST_START or start >= GUEST_END:
            continue
        if not GUEST_START <= start < end <= GUEST_END:
            raise ValueError('unsupported Junction guest mapping across reservation bounds')
        # The initial PROT_NONE reservation starts at the lower bound. The
        # guest brk can replace its prefix with private anonymous heap pages.
        if (not reservation and start == boundary and not path
                and (offset, dev, inode) == ('00000000', '00:00', '0')):
            if perms == '---p':
                reservation = True
            elif perms != 'rw-p':
                raise ValueError('unsupported Junction guest reservation prefix')
            boundary = end
        scoped.append(line)
    if not reservation:
        raise ValueError('unsupported Junction guest identity: expected reservation is absent')
    return scoped


def verify_maps(proc, maps, exe, memcached_sha, libevent_sha, *, stack):
    wanted = {'memcached': memcached_sha, 'libevent': libevent_sha}
    found = {}
    failures = []
    seen = set()
    lines = guest_map_rows(maps) if stack == 'junction' else maps.splitlines()
    for line in lines:
        fields = line.split(maxsplit=5)
        if len(fields) != 6:
            continue
        span, perms, _, dev, inode, path = fields
        if 'x' not in perms or not path.startswith('/') or inode == '0':
            continue
        path = path.replace(r'\012', '\n')
        identity = (tuple(int(part, 16) for part in dev.split(':')), int(inode))
        is_exe = identity == (tuple(exe['device']), exe['inode'])
        if stack == 'junction' and is_exe:
            raise ValueError('unsupported Junction guest identity: runtime executable inside reservation')
        if identity in seen:
            continue
        try:
            record = mapping_file(proc, span, path, identity)
        except (OSError, ValueError) as exc:
            failures.append(f'{path}: {exc}')
            continue
        seen.add(identity)
        for name, digest in wanted.items():
            if record['sha256'] == digest:
                if name == 'memcached' and stack == 'linux' and not is_exe:
                    continue
                found[name] = dict(path=path, range=span, **record)
    if found.keys() != wanted.keys():
        missing = sorted(wanted.keys() - found.keys())
        raise ValueError(f'unsupported executable mapping identity for {missing}; '
                         f'file lookup errors: {failures}')
    return found


def machine():
    return dict(monotonic_ns=time.monotonic_ns(), wall_ns=time.time_ns(),
        interrupts=observe('/proc/interrupts'), softirqs=observe('/proc/softirqs'),
        cpustat=observe('/proc/stat'),
        network={p.name: observe(p).strip() for p in Path('/sys/class/net', NIC, 'statistics').glob('*')},
        freq={str(n): observe(f'/sys/devices/system/cpu/cpu{n}/cpufreq/scaling_governor').strip()
              for n in range(32)},
        busy_poll=observe('/proc/sys/net/core/busy_poll').strip(),
        busy_read=observe('/proc/sys/net/core/busy_read').strip(),
        nic=output(['ethtool', '-S', NIC]), routes=output(['ip', '-4', 'route', 'show', 'dev', NIC]))


def process(pid, maps):
    proc = PROC / str(pid)
    return dict(monotonic_ns=time.monotonic_ns(), pid=pid, maps=maps,
                stat=read(proc / 'stat'), sched=observe(proc / 'sched'),
                threads={d.name: dict(name=read(d / 'comm').strip(), stat=read(d / 'stat'),
                                      schedstat=read(d / 'schedstat'),
                                      cpus=sorted(os.sched_getaffinity(int(d.name))))
                         for d in (proc / 'task').iterdir()})


def child_exited(child):
    return os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def terminate(child):
    # Reserve the session leader PID until all descendants have been signalled.
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(child.pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            if sys.platform != 'darwin' or not child_exited(child):
                raise
        if sig == signal.SIGTERM:
            until = time.monotonic() + max(0, min(3, STOP_AT - time.time() - 1))
            while not child_exited(child) and time.monotonic() < until:
                time.sleep(.04)
    child.wait(timeout=2)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('stack', choices=['linux', 'junction'])
    p.add_argument('instance')
    p.add_argument('port', type=int)
    p.add_argument('seconds', type=int)
    p.add_argument('--cpu', type=int, default=4)
    p.add_argument('--threads', type=int, choices=[1, 4], default=1)
    p.add_argument('--control-port', type=int, default=42)
    p.add_argument('--launch-token')
    a = p.parse_args()
    if os.geteuid() != 0 or read(PROC / 'sys/kernel/random/boot_id').strip() != BOOT:
        p.error('wrong server boot or supervisor uid')
    if not (re.fullmatch(r'[A-Za-z0-9][a-zA-Z0-9_-]{1,75}', a.instance)
            and 42000 <= a.port <= 47999 and 1 <= a.seconds <= 1800
            and a.cpu in (4, 5) and (a.threads == 1 or a.stack == 'linux')
            and (a.launch_token is None or re.fullmatch(r'[0-9a-f]{32}', a.launch_token))):
        p.error('invalid service instance, launch token, port, duration, CPU or threads')
    if time.time() >= LAUNCH_AT or time.time() + a.seconds + 15 >= STOP_AT:
        p.error('outside authorized launch window')

    base = ROOT / 'followup'
    folder = base / 'services' / a.instance
    if folder.resolve() != folder:
        p.error('unexpected service folder')
    folder.mkdir(mode=0o755, exist_ok=False, parents=True)
    stop = [False]
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.__setitem__(0, True))

    child = None
    verified = None
    reason = 'admission_failure'
    error = None
    latest = None
    context = dict(stack=a.stack, instance=a.instance, port=a.port, threads=a.threads,
                   boot=BOOT, launch_token=a.launch_token)
    dump(folder / 'launch.json', context)
    try:
        manifest_path = base / 'software.json'
        manifest = json.loads(read(manifest_path))
        elf = base / MEMCACHED
        exe_path = ROOT / RUNTIME if a.stack == 'junction' else elf
        elf_sha = staged_digest(manifest, elf)
        exe_sha = staged_digest(manifest, exe_path)
        libevents = {staged_digest(manifest, Path(path)) for path in manifest
                     if Path(path).name.startswith('libevent')}
        if len(libevents) != 1:
            raise ValueError('expected one staged Memcached libevent SHA-256')
        libevent_sha = next(iter(libevents))
        for path, digest in ((elf, elf_sha), (exe_path, exe_sha)):
            if file_identity(path)['sha256'] != digest:
                raise ValueError(f'staged software drift: {path}')
        user = pwd.getpwnam('jahnke')
        args = [str(elf), '-l', IP, '-p', str(a.port), '-U', '0', '-t', str(a.threads),
                '-m', '64', '-c', '256', '-B', 'ascii']
        env = dict(os.environ)
        private_lib = str(base / 'deps/usr/lib/x86_64-linux-gnu')
        tree = ROOT / 'baseline'
        if a.stack == 'linux':
            cpus = str(a.cpu) if a.threads == 1 else '4,5,6,7'
            cmd = ['setpriv', '--reuid', str(user.pw_uid), '--regid', str(user.pw_gid),
                   '--init-groups', 'taskset', '-c', cpus, 'env',
                   'LD_LIBRARY_PATH=' + private_lib, *args]
        else:
            env['DROP_PRIV_UID'] = str(user.pw_uid)
            cmd = [str(exe_path), str(ROOT / 'directpath-qs.config'),
                   '--interpreter_path=' + str(tree / 'install/bin/ld.so'),
                   '--glibc_path=' + str(tree / 'install/lib') + '/',
                   '--ld_path=' + private_lib, f'--uid={user.pw_uid}', f'--gid={user.pw_gid}', f'--port={a.control_port}',
                   '--', *args]
        dump(folder / 'before.json', machine())
        phase = host_phase(a.stack, manifest, ROOT, PROC, MODULES)
        context.update(argv=cmd, limit=a.seconds, started=time.time(), phase=phase,
                       server_elf_sha256=elf_sha, libevent_sha256=libevent_sha,
                       runtime_sha256=exe_sha if a.stack == 'junction' else None)
        dump(folder / 'launch.json', context)
        if stop[0] or (folder / 'STOP').exists():
            raise RuntimeError('service stopped before spawn')
        if time.time() >= LAUNCH_AT or time.time() + a.seconds + 15 >= STOP_AT:
            raise RuntimeError('outside authorized launch window at spawn')

        with (folder / 'service.log').open('x') as log, (folder / 'task-samples.jsonl').open('x') as samples:
            child = subprocess.Popen(cmd, env=env, stdout=log, stderr=subprocess.STDOUT,
                                     start_new_session=True)
            launched = time.monotonic()
            ready_by = launched + min(a.seconds, 20)
            deadline = launched + a.seconds
            reason = 'child_exit'
            next_ticks = 0
            proc = PROC / str(child.pid)
            while not child_exited(child):
                now = time.monotonic()
                if stop[0] or (folder / 'STOP').exists():
                    reason = 'requested'
                    break
                if now >= deadline or time.time() >= STOP_AT - 5:
                    reason = 'watchdog'
                    break
                if now >= next_ticks:
                    if verified is None:
                        try:
                            maps = read(proc / 'maps')
                            latest = dict(pid=child.pid, maps=maps)
                            exe = check_exe(proc, exe_path, exe_sha)
                            latest['exe'] = exe
                            mapped = verify_maps(proc, maps, exe, elf_sha, libevent_sha, stack=a.stack)
                            ranges = {entry['range'] for entry in mapped.values()}
                            rows = {line for line in maps.splitlines()
                                    if line.partition(' ')[0] in ranges}
                            current_maps = read(proc / 'maps')
                            current_rows = (guest_map_rows(current_maps) if a.stack == 'junction'
                                            else current_maps.splitlines())
                            if (not rows <= set(current_rows) or os.readlink(proc / 'exe') != exe['path']
                                    or child_exited(child)):
                                raise ValueError('service changed during mapping verification')
                            try:
                                latest.update(process(child.pid, maps))
                            except OSError:
                                pass  # The full maps and executable identity remain available.
                            if (stop[0] or (folder / 'STOP').exists() or time.monotonic() >= ready_by
                                    or time.time() >= STOP_AT - 5):
                                raise ValueError('service stopped or verification window elapsed')
                            dump(folder / 'process-maps.json', latest)
                            ready = {**context, 'pid': child.pid, 'exe': exe, 'mapped': mapped,
                                     'verified_wall_ns': time.time_ns()}
                            if a.stack == 'junction':
                                ready['mapping_scope'] = 'junction_guest'
                            dump(folder / 'verified-server.json', ready)
                            verified = ready
                            error = None
                        except (OSError, ValueError) as exc:
                            error = str(exc)
                    try:
                        data = process(child.pid, '')
                        data.pop('maps')
                        data.pop('sched')
                        samples.write(json.dumps(data) + '\n')
                        samples.flush()
                    except OSError:
                        pass   # A worker thread can exit during the sample.
                    next_ticks = time.monotonic() + 1
                if verified is None and time.monotonic() >= ready_by:
                    reason = 'unverified_mappings'
                    break
                time.sleep(.1)
    except BaseException as exc:
        error = str(exc)
        raise
    finally:
        if child is not None:
            terminate(child)
        if verified is None and latest is not None:
            dump(folder / 'process-maps.json', latest)
        dump(folder / 'stop.json', dict(reason=reason, error=error, finished=time.time(),
                                        returncode=None if child is None else child.returncode,
                                        pid=None if child is None else child.pid,
                                        maps_observed=latest is not None, verified=verified is not None))
        if child is not None:
            dump(folder / 'after.json', machine())
    if reason != 'requested' or verified is None or child.returncode is None:
        raise SystemExit(1)


if __name__ == '__main__':
    main()

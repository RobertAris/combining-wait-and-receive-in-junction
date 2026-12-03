#!/usr/bin/env python3
"""Bounded server actor for the Junction tenant-churn experiment.

Invoke as root via taskset -c 0 in a dedicated system.slice systemd service.
Use junction-churn-CASE.service or junction-churn-CASE-ACTION.service. The
unit needs Type=simple or exec, Restart=no, KillMode=control-group,
SendSIGKILL=yes, RuntimeMaxSec <= 60s and TimeoutStopSec <= 15s. Its cgroup must
allow CPU 4 and, for shared IAS, CPU 2. Stop the unit on controller disconnect
if the transport does not deliver a signal to the actor.
Wait for runtime.config before starting the IAS worker. Invoke sentinel only
after the controller has verified the measured GET epoch ended. The actor
checks the same CASE's successful pulse/quiet and finished IAS worker receipts.
The controller must prove measured GET and worker residency coverage from raw
evidence. All host_ns fields use the server's monotonic clock.

ROOT/followup/churn/CASE/ACTION is reserved once. It contains runtime.config,
actor.json (schema_version 1), and slot-N.log for each attempted launch, with
N=1..6 for pulse and N=1 for sentinel. actor.json contains case/action/mode,
boot, unit, supervisor, scheduler, software (manifest and ELF digests and file
stamps), config, argv/env, and worker_input (first flushed line, its hash and
source identity). Sentinel adds preceding_actor and worker_receipt hashes.
The slots array has number, intended_host_ns, deadline_host_ns, dispatch_host_ns,
start_host_ns, popen_return_host_ns, exit_host_ns, cleanup_finished_host_ns,
finished_host_ns, child, log, registration, version_line, returncode, timed_out,
error and ok. Unreached
or inapplicable fields are null. Quiet runs the six readiness/deadline gates
without a child or log. A slot succeeds only if dispatch through completion
fits the original 750ms gate. The top-level ok is authoritative. On failure
already captured evidence and logs are retained. An occupied action directory
is reported on stderr and left intact.
"""

import argparse
from contextlib import contextmanager, ExitStack
import datetime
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

# Host and runtime paths match the pinned host_service.py and hardware-queue
# worker profiles. Shared IAS uses an overlay of the original software manifest.
ROOT = Path('/users/jahnke/junction-dec02-stretch-329924/server')
BOOT = '55c9e9ad-ad82-4822-b0e4-807c6e312591'
LAUNCH_AT = datetime.datetime.fromisoformat('2026-12-03T07:15:00-05:00').timestamp()
STOP_AT = datetime.datetime.fromisoformat('2026-12-03T07:30:00-05:00').timestamp()
PROC = Path('/proc')
CGROUP = Path('/sys/fs/cgroup')
MODULES = Path('/sys/module')
RUNTIME = 'baseline/build/junction/junction_run'
STOCK_IO = 'baseline/lib/caladan/iokerneld'
MEMCACHED = 'followup/service-bin/usr/bin/memcached'
WORKER = 'followup/verified_compress_stream'
IAS_ARGS = ['ias', 'nobw', 'noht', 'noidlefastwake', 'numanode', '-1', '2,3,4',
            'nicpci', '0000:41:00.0']
CONFIG = """host_addr 10.10.1.4
host_netmask 255.255.255.0
host_gateway 10.10.1.2
runtime_kthreads 1
runtime_spinning_kthreads 0
runtime_guaranteed_kthreads 0
runtime_priority be
runtime_qdelay_us 1
runtime_quantum_us 0
enable_directpath qs
"""
VERSION = b'memcached 1.6.24'
CASE = re.compile(r'jf-ch[ap][a-z0-9-]{0,64}')
SHA = re.compile(r'[0-9a-f]{64}')
PATH = '/usr/sbin:/usr/bin:/sbin:/bin'
NSEC = 1_000_000_000
GATE = 750_000_000
READY_WAIT = 12 * NSEC
CLEANUP = 2
LIMIT = 512 * 1024
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
FAILURES = (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def unique_object(pairs):
    obj = dict(pairs)
    require(len(pairs) == len(obj), 'duplicate JSON key')
    return obj


def decode(data):
    return json.loads(data, object_pairs_hook=unique_object)


def arguments(argv):
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('pulse', 'quiet', 'sentinel'))
    parser.add_argument('case')
    parser.add_argument('mode', choices=('hw50', 'shared'))
    parser.add_argument('pid', metavar='PID')
    parser.add_argument('ticks', metavar='START_TICKS')
    parser.add_argument('sha', metavar='SCHED_SHA')
    args = parser.parse_args(argv)
    if (not CASE.fullmatch(args.case) or not SHA.fullmatch(args.sha)
            or not re.fullmatch(r'[1-9][0-9]{0,9}', args.pid)
            or not re.fullmatch(r'[1-9][0-9]{0,19}', args.ticks)):
        parser.error('invalid CASE, scheduler PID, START_TICKS or SCHED_SHA')
    args.pid, args.ticks = int(args.pid), int(args.ticks)
    return args


def stamp(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


@contextmanager
def regular(path):
    with os.fdopen(os.open(path, FILE_FLAGS), 'rb') as stream:
        require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), f'not regular: {path}')
        yield stream


def stable_file(path, *, elf=False):
    require(path.resolve(strict=True) == path, f'unexpected staged path: {path}')
    with regular(path) as stream:
        before = stamp(os.fstat(stream.fileno()))
        if elf:
            header = stream.read(64)
            require(len(header) == 64 and header[:6] == b'\x7fELF\x02\x01',
                    f'expected a 64-bit little-endian ELF: {path}')
            stream.seek(0)
            sha = hashlib.file_digest(stream, 'sha256').hexdigest()
            data = None
        else:
            data = stream.read(LIMIT + 1)
            require(len(data) <= LIMIT, f'oversized file: {path}')
            sha = digest(data)
        witness = dict(path=str(path), sha256=sha, stamp=before)
        if elf:
            witness['header_sha256'] = digest(header)
        require(stamp(os.fstat(stream.fileno())) == before, f'file changed while reading: {path}')
    recheck_file(witness)
    return data, witness


def recheck_file(witness):
    path = Path(witness['path'])
    require(path.resolve(strict=True) == path and stamp(path.stat()) == witness['stamp'],
            f'staged file changed: {path}')


def proc_stat(path):
    head, sep, tail = (path / 'stat').read_text().rpartition(') ')
    fields = tail.split()
    require(sep and head.startswith(f'{path.name} (') and len(fields) >= 37,
            f'invalid proc stat: {path}')
    return dict(pid=int(path.name), state=fields[0], ppid=int(fields[1]), pgrp=int(fields[2]),
                session=int(fields[3]), start_ticks=int(fields[19]), cpu=int(fields[36]),
                user_ticks=int(fields[11]), system_ticks=int(fields[12]))


def alive(info):
    return info['state'] not in ('Z', 'X', 'x')


def identity(info):
    return tuple(info[key] for key in ('pid', 'start_ticks', 'ppid', 'pgrp', 'session'))


def proc_words(path):
    data = path.read_bytes().rstrip(b'\0')
    return [os.fsdecode(word) for word in data.split(b'\0')] if data else []


def proc_group(proc):
    rows = (proc / 'cgroup').read_text().splitlines()
    require(len(rows) == 1 and rows[0].startswith('0::/'), 'expected unified cgroup membership')
    return rows[0][3:]


def duration(text):
    units = {'h': 3600, 'min': 60, 's': 1, 'ms': .001, 'us': .000001, 'µs': .000001}
    total = 0
    for part in text.split():
        match = re.fullmatch(r'([0-9]+(?:\.[0-9]+)?)(h|min|s|ms|us|µs)', part)
        require(match is not None, f'unbounded or unreadable systemd duration: {text}')
        total += float(match[1]) * units[match[2]]
    return total


def system_output(argv):
    return subprocess.run(argv, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env={'PATH': PATH, 'LC_ALL': 'C'}, timeout=2).stdout


def placement(proc, cpu):
    info = proc_stat(proc)
    require(alive(info) and info['cpu'] == cpu and os.sched_getaffinity(info['pid']) == {cpu}
            and os.sched_getscheduler(info['pid']) == os.SCHED_OTHER,
            f'wrong task placement: PID {info["pid"]} requires CPU {cpu} and SCHED_OTHER')
    return dict(info, cpus=[cpu], policy='SCHED_OTHER')


def guard_time(stopped, *, launch=True):
    signum = stopped()
    require(signum is None, f'interrupted by signal {signum}')
    now = time.time()
    require((not launch or now < LAUNCH_AT) and now + CLEANUP < STOP_AT,
            'outside authorized launch window')


def boot():
    observed = (PROC / 'sys/kernel/random/boot_id').read_text().strip()
    require(observed == BOOT, f'wrong server boot: {observed}')
    return observed


def unit_identity(args, supervisor):
    proc = PROC / str(supervisor['pid'])
    group = proc_group(proc)
    base = f'junction-churn-{args.case}'
    names = (f'{base}.service', f'{base}-{args.action}.service')
    unit = Path(group).name
    require(unit in names and group == f'/system.slice/{unit}', 'wrong actor systemd unit')
    keys = ('Id', 'LoadState', 'ActiveState', 'MainPID', 'ControlGroup', 'Type', 'Restart',
            'KillMode', 'SendSIGKILL', 'RuntimeMaxUSec', 'TimeoutStopUSec')
    command = ['systemctl', 'show', *(f'--property={key}' for key in keys), unit]
    values = dict(line.split('=', 1) for line in system_output(command).decode().splitlines())
    require(values['Id'] == unit and values['ControlGroup'] == group
            and values['LoadState'] == 'loaded' and values['ActiveState'] in ('active', 'activating')
            and values['Type'] in ('simple', 'exec') and values['Restart'] == 'no'
            and values['KillMode'] == 'control-group' and values['SendSIGKILL'] == 'yes',
            'unexpected systemd unit state or cleanup policy')
    runtime = duration(values['RuntimeMaxUSec'])
    timeout_stop = duration(values['TimeoutStopUSec'])
    require(0 < runtime <= 60 and 0 < timeout_stop <= 15
            and time.time() + runtime + timeout_stop < STOP_AT, 'unsafe unit time bound')
    main = int(values['MainPID'])
    chain = [supervisor]
    while chain[-1]['pid'] != main:
        parent = chain[-1]['ppid']
        require(parent > 1 and len(chain) < 8 and proc_group(PROC / str(parent)) == group,
                'actor is outside the systemd main process lineage')
        parent_info = proc_stat(PROC / str(parent))
        require(alive(parent_info), 'actor systemd ancestor is no longer live')
        chain.append(parent_info)
    directory = CGROUP / group.lstrip('/')
    info = directory.stat()
    cpus = effective_cpus(directory)
    required = {0, 4, 2} if args.mode == 'shared' else {0, 4}
    require(required <= cpus, 'actor unit excludes a required CPU')
    return dict(name=unit, cgroup=group, path=str(directory), device=info.st_dev, inode=info.st_ino,
                properties=values, lineage=chain, cpus=sorted(cpus))


def effective_cpus(directory):
    for parent in (directory, *directory.parents):
        try:
            text = (parent / 'cpuset.cpus.effective').read_text().strip()
        except FileNotFoundError:
            require(parent != CGROUP, 'unavailable cgroup CPU placement')
            continue
        if text:
            cpus = set()
            for part in text.split(','):
                first, _, last = part.partition('-')
                cpus.update(range(int(first), int(last or first) + 1))
            return cpus
        require(parent != CGROUP, 'empty cgroup CPU placement')
    raise ValueError('unavailable cgroup CPU placement')


def unit_members(unit):
    directory = Path(unit['path'])
    current = directory.stat()
    require((current.st_dev, current.st_ino) == (unit['device'], unit['inode']),
            'actor systemd cgroup changed')
    return {int(pid) for pid in (directory / 'cgroup.procs').read_text().split()}


def check_supervisor(unit):
    allowed = {member['pid'] for member in unit['lineage']}
    require(unit_members(unit) == allowed, 'unexpected process in the actor unit')
    for member in unit['lineage']:
        proc = PROC / str(member['pid'])
        current = proc_stat(proc)
        require(alive(current) and identity(current) == identity(member)
                and proc_group(proc) == unit['cgroup'],
                'actor unit lineage changed')
    require(sorted(effective_cpus(Path(unit['path']))) == unit['cpus'],
            'actor unit effective CPU placement changed')
    placement(PROC / str(os.getpid()), 0)


@contextmanager
def output_directory(args):
    base = ROOT / 'followup'
    require(base.resolve(strict=True) == base, 'unexpected staging directory')
    with ExitStack() as stack:
        def directory(name, parent=None):
            fd = os.open(name, DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        def owned(name, parent):
            created = False
            try:
                os.mkdir(name, 0o711, dir_fd=parent)
                created = True
            except FileExistsError:
                pass
            fd = directory(name, parent)
            if created:
                os.fchmod(fd, 0o711)
            info = os.fstat(fd)
            require(info.st_uid == os.geteuid() and info.st_mode & 0o022 == 0 and info.st_mode & 0o001,
                    f'expected a root-owned destination directory: {name}')
            return fd

        churn = owned('churn', directory(base))
        fcntl.flock(churn, fcntl.LOCK_EX | fcntl.LOCK_NB)
        case = owned(args.case, churn)
        os.mkdir(args.action, 0o711, dir_fd=case)
        leaf = directory(args.action, case)
        os.fchmod(leaf, 0o711)
        folder = base / 'churn' / args.case / args.action
        yield folder, PROC / 'self/fd' / str(leaf)


def scheduler_path(args):
    if args.mode == 'shared':
        return ROOT / 'followup/shared-control' / args.sha / 'iokerneld'
    return ROOT / STOCK_IO


def load_software(args):
    raw, primary = stable_file(ROOT / 'followup/software.json')
    pins = decode(raw)
    require(isinstance(pins, dict), 'invalid primary software manifest')
    manifests = [primary]
    path = scheduler_path(args)
    if args.mode == 'shared':
        raw, overlay = stable_file(ROOT / 'followup/share-software.json')
        require(str(path) not in pins and decode(raw) == {**pins, str(path): args.sha},
                'shared software manifest differs from the pinned overlay')
        pins[str(path)] = args.sha
        manifests.append(overlay)
    require(pins.get(str(path)) == args.sha, 'scheduler digest differs from manifest')
    files = {}
    for role, path in (('runtime', ROOT / RUNTIME), ('memcached', ROOT / MEMCACHED),
                       ('scheduler', path)):
        _, record = stable_file(path, elf=True)
        require(record['sha256'] == pins.get(str(path)), f'{role} staged SHA-256 mismatch')
        files[role] = record
    return dict(manifests=manifests, files=files)


def scheduler(args, executable, previous=None):
    proc = PROC / str(args.pid)
    info = placement(proc, 3)
    require(info['start_ticks'] == args.ticks, 'scheduler PID/start ticks mismatch')
    argv = proc_words(proc / 'cmdline')
    require(argv == [executable['path'], *IAS_ARGS], 'wrong IAS scheduler argv')
    share = [word for word in proc_words(proc / 'environ') if word.startswith('CALADAN_SHARE_CONTROL=')]
    require(share == (['CALADAN_SHARE_CONTROL=1'] if args.mode == 'shared' else []),
            'wrong scheduler control-sharing opt-in')
    verify_exe(proc, executable)
    threads = {}
    for task in sorted((proc / 'task').iterdir()):
        cpu = 3 if task.name == proc.name or args.mode == 'shared' else 2
        threads[task.name] = placement(task, cpu)
    require(proc.name in threads and len(threads) >= 2
            and identity(proc_stat(proc)) == identity(info), 'incomplete or changed IAS scheduler')
    if previous is not None:
        starts = {tid: identity(thread) for tid, thread in threads.items()}
        require(starts == {tid: identity(thread) for tid, thread in previous['threads'].items()},
                'IAS scheduler thread identity changed')
    return dict(info, argv=argv, opt_in=share, threads=threads, executable=executable,
                app_cpus=[2, 4] if args.mode == 'shared' else [4])


def verify_exe(proc, executable):
    require(os.readlink(proc / 'exe') == executable['path']
            and stamp((proc / 'exe').stat()) == executable['stamp'],
            f'live executable does not match staged identity: {proc}')


def host_phase():
    require((MODULES / 'ksched').is_dir(), 'missing ksched module')
    devices = decode(system_output(['ip', '-j', '-4', 'address', 'show']))
    require(isinstance(devices, list) and devices, 'missing host IPv4 inventory')
    addresses = {addr.get('local') for device in devices for addr in device.get('addr_info', [])}
    require(not addresses.intersection({'10.10.1.1', '10.10.1.3', '10.10.1.4'}),
            'Junction data address is configured on the host')
    return dict(ipv4=devices, ksched=True, bdf=IAS_ARGS[-1])


def check_port():
    for proc in PROC.glob('[0-9]*'):
        try:
            argv = proc_words(proc / 'cmdline')
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if not argv or argv[0] != str(ROOT / RUNTIME):
            continue
        options = argv[:argv.index('--')] if '--' in argv else argv
        require('--port=47' not in options and ('--port', '47') not in zip(options, options[1:]),
                f'existing Junction tenant occupies control port 47: {proc.name}')


def runtime_args(config, user, port, guest_args):
    return [str(ROOT / RUNTIME), str(config),
            f'--interpreter_path={ROOT}/baseline/install/bin/ld.so',
            f'--glibc_path={ROOT}/baseline/install/lib/',
            f'--ld_path={ROOT}/followup/deps/usr/lib/x86_64-linux-gnu',
            f'--uid={user.pw_uid}', f'--gid={user.pw_gid}', f'--port={port}', '--', *guest_args]


def input_directory(path):
    require(path.resolve(strict=True) == path, f'unexpected worker input path: {path}')
    info = path.stat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and info.st_mode & 0o022 == 0,
            'worker input directory is not supervisor-owned')
    return [info.st_dev, info.st_ino]


def first_line(path):
    with regular(path) as stream:
        info = os.fstat(stream.fileno())
        require(info.st_uid == os.geteuid() and info.st_mode & 0o022 == 0,
                'untrusted worker sample file')
        line = stream.readline(LIMIT + 1)
        require(len(line) <= LIMIT, 'oversized first worker sample')
        return line, [info.st_dev, info.st_ino]


def validate_row(row, armed, seen, args):
    timestamp = row['host_ns']
    require(type(timestamp) is int and armed <= timestamp <= seen < timestamp + NSEC,
            'stale or shifted first worker sample')
    sched = row['scheduler']
    require((sched['pid'], sched['start_ticks'], sched['cpu']) == (args.pid, args.ticks, 3)
            and alive(sched), 'first worker sample names the wrong scheduler')
    worker = row['worker']
    require(all(type(worker[key]) is int and worker[key] > 1
                for key in ('pid', 'ppid', 'start_ticks', 'pgrp', 'session'))
            and worker['pid'] == worker['pgrp'] == worker['session'] and alive(worker),
            'first worker sample lacks an owned child session')
    eligible = [2, 4] if args.mode == 'shared' else [4]
    require(worker['cpu'] in eligible and row['cpus'] in [[cpu] for cpu in eligible],
            'first worker sample is outside its application CPUs')


def worker_live(source, args, user, software, *, initial=False):
    folder = Path(source['folder'])
    file = folder / 'samples.jsonl'
    require(input_directory(folder) == source['directory_id']
            and first_line(file) == (source['line'].encode(), source['file_id']),
            'first worker sample or source directory changed')
    worker = source['row']['worker']
    supervisor = PROC / str(worker['ppid'])
    sample = placement(supervisor, 0)
    helper = 'guest_file_shared_1.py' if args.mode == 'shared' else 'guest_file_hw_1.py'
    argv = proc_words(supervisor / 'cmdline')
    require(len(argv) == 4 and Path(argv[0]).name == 'python3'
            and argv[1:] == [str(ROOT / 'followup' / helper), args.case, '8'],
            'wrong live worker supervisor or CASE')
    status = (supervisor / 'status').read_text()
    require(re.search(r'^Uid:[ \t]+0[ \t]+0[ \t]+0[ \t]+0$', status, re.MULTILINE),
            'worker supervisor is not root')
    proc = PROC / str(worker['pid'])
    before = proc_stat(proc)
    require(alive(before) and identity(before) == identity(worker)
            and proc_group(proc) == proc_group(supervisor), 'worker runtime or lineage changed')
    require(proc_words(proc / 'cmdline') == runtime_args(
        folder / 'runtime.config', user, 46, [str(ROOT / WORKER), '8', '-']), 'wrong worker argv')
    verify_exe(proc, software['files']['runtime'])
    eligible = {2, 4} if args.mode == 'shared' else {4}
    affinity = os.sched_getaffinity(worker['pid'])
    require(len(affinity) == 1 and affinity <= eligible and before['cpu'] in eligible,
            'worker moved off its application CPUs')
    if initial:
        config, witness = stable_file(folder / 'runtime.config')
        require(config == CONFIG.replace('10.10.1.4', '10.10.1.3').encode(),
                'wrong worker BE configuration')
        source.update(supervisor=dict(sample, argv=argv), config=witness)
    else:
        require(identity(sample) == identity(source['supervisor']), 'worker supervisor changed')
        recheck_file(source['config'])
    after, parent = proc_stat(proc), proc_stat(supervisor)
    require(alive(after) and alive(parent) and identity(after) == identity(worker)
            and identity(parent) == identity(sample), 'worker changed during validation')


def wait_first(args, armed, stopped):
    folder = ROOT / 'followup/ias' / args.case
    pending_dir = pending_file = None
    prefix = b''
    while time.monotonic_ns() < armed + READY_WAIT:
        guard_time(stopped)
        try:
            directory = input_directory(folder)
        except FileNotFoundError:
            require(pending_dir is None, 'worker input directory disappeared')
        else:
            require(pending_dir in (None, directory), 'worker input directory was replaced')
            pending_dir = directory
            try:
                line, file_id = first_line(folder / 'samples.jsonl')
            except FileNotFoundError:
                require(pending_file is None, 'worker sample file disappeared')
            else:
                require(pending_file in (None, file_id), 'worker sample file was replaced')
                pending_file = file_id
                require(line.startswith(prefix), 'partial first worker sample was replaced')
                if line.endswith(b'\n'):
                    observed = time.monotonic_ns()
                    row = decode(line)
                    validate_row(row, armed, observed, args)
                    return dict(folder=str(folder), directory_id=directory, file_id=file_id,
                                line=line.decode(), sha256=digest(line), row=row, observed_host_ns=observed)
                prefix = line
        time.sleep(.01)
    raise ValueError('timed out waiting for the first flushed worker sample')


def sentinel_input(args, folder, receipt):
    prior = [folder.parent / action / 'actor.json' for action in ('pulse', 'quiet')
             if os.path.lexists(folder.parent / action)]
    require(len(prior) == 1, 'sentinel needs exactly one preceding CASE action')
    raw, witness = stable_file(prior[0])
    actor = decode(raw)
    require(actor['ok'] is True and actor['case'] == args.case and actor['mode'] == args.mode
            and actor['boot'] == BOOT and actor['action'] == prior[0].parent.name
            and actor['software'] == receipt['software']
            and identity(actor['scheduler']) == identity(receipt['scheduler']),
            'sentinel predecessor has a different CASE, phase or executable identity')
    source = actor['worker_input']
    worker = Path(source['folder'])
    require(worker == ROOT / 'followup/ias' / args.case
            and input_directory(worker) == source['directory_id']
            and first_line(worker / 'samples.jsonl') == (source['line'].encode(), source['file_id']),
            'sentinel worker input identity changed')
    raw, worker_witness = stable_file(worker / 'receipt.json')
    completed = decode(raw)
    require(completed['ok'] is True and completed['id'] == args.case and completed['boot'] == BOOT
            and completed['first_verified_ready_host_ns'] == source['row']['host_ns']
            and identity(completed['child']) == identity(source['row']['worker'])
            and (completed['scheduler']['pid'], completed['scheduler']['start_ticks'])
            == (args.pid, args.ticks)
            and actor['finished_host_ns'] <= completed['exit_host_ns'] <= time.monotonic_ns(),
            'sentinel requires the same successfully finished IAS worker')
    receipt.update(worker_input=source, preceding_actor=witness, worker_receipt=worker_witness)


def slot_record(number):
    return dict(number=number, intended_host_ns=None, deadline_host_ns=None, dispatch_host_ns=None,
                start_host_ns=None, popen_return_host_ns=None, exit_host_ns=None,
                cleanup_finished_host_ns=None,
                finished_host_ns=None, child=None, log=None, registration=None, version_line=None,
                returncode=None, timed_out=False, error=None, ok=False)


def wait_slot(slot, stopped):
    while True:
        guard_time(stopped)
        now = time.monotonic_ns()
        remaining = slot['intended_host_ns'] - now
        if remaining <= 0:
            slot['dispatch_host_ns'] = now
            check_gate(slot, now)
            return
        time.sleep(min(.01, remaining / NSEC))


def check_gate(slot, now):
    if now > slot['deadline_host_ns']:
        slot['timed_out'] = True
        raise ValueError('slot exceeded its original 750 ms gate')


def child_exited(child):
    return os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def owned_child(child, unit, expected=None):
    proc = PROC / str(child.pid)
    info = proc_stat(proc)
    require(info['ppid'] == os.getpid() and info['pgrp'] == info['session'] == child.pid,
            'child is outside the owned session')
    require(expected is None or identity(info) == identity(expected), 'owned child identity changed')
    # Linux omits zombies from cgroup.procs. The unreaped child still
    # reserves the session leader PID and its group.
    if alive(info):
        info['cgroup'] = proc_group(proc)
        require(info['cgroup'] == unit['cgroup'] or child_exited(child),
                'live child is outside the owned unit')
    return info


def observe_runtime(child, slot, unit, scheduler_info, executable):
    proc = PROC / str(child.pid)
    record = slot['child']
    before = owned_child(child, unit, record['at_spawn'])
    if not alive(before):
        return
    try:
        current = os.readlink(proc / 'exe')
        if current == '/usr/bin/taskset' and record['first_runtime'] is None:
            return
        require(current == executable['path'], 'unexpected executable in transient tenant')
        verify_exe(proc, executable)
        cpus = os.sched_getaffinity(child.pid)
        after = owned_child(child, unit, before)
    except (FileNotFoundError, ProcessLookupError):
        if child_exited(child):
            return
        # Linux can drop /proc/PID/exe during exit before waitid observes
        # WEXITED. Only a previously verified runtime gets a bounded reap
        # grace, inside its original slot. No other live image is admitted.
        if record['first_runtime'] is not None:
            deadline = min(slot['deadline_host_ns'], time.monotonic_ns() + 50_000_000)
            while time.monotonic_ns() < deadline:
                if child_exited(child):
                    return
                time.sleep(.001)
        raise
    eligible = scheduler_info['app_cpus']
    if alive(after):
        require(after['cpu'] in eligible and len(cpus) == 1 and cpus <= set(eligible),
                'live tenant placement outside its application CPUs')
        info = dict(after, cpus=sorted(cpus), observed_host_ns=time.monotonic_ns())
        if record['first_runtime'] is None:
            record['first_runtime'] = info
        record['last_runtime'] = info


def clean_child(child, slot, unit):
    # Keep the leader unreaped to reserve its PID and its setsid process group.
    # A bounded systemd control-group stop covers failures outside this group.
    record = slot['child']
    record['before_cleanup'] = owned_child(child, unit, record['at_spawn'])
    ancestors = {member['pid'] for member in unit['lineage']}
    running = slot['exit_host_ns'] is None
    try:
        record['other_unit_pids'] = sorted(unit_members(unit) - ancestors - {child.pid})
        if running:
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            deadline = time.monotonic_ns() + 100_000_000
            while not child_exited(child) and time.monotonic_ns() < deadline:
                time.sleep(.005)
    finally:
        if running or record['other_unit_pids'] != []:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        slot['returncode'] = child.wait(timeout=1)
        slot['cleanup_finished_host_ns'] = time.monotonic_ns()
        if slot['exit_host_ns'] is None:
            slot['exit_host_ns'] = slot['cleanup_finished_host_ns']
            record['exit_observation'] = 'owned_reap'
    record['unit_clean'] = unit_members(unit) == ancestors
    require(record['unit_clean'] and not record['other_unit_pids'],
            'unexpected tenant descendants in the dedicated unit')


def drain(child, output, captured):
    while True:
        try:
            data = os.read(child.stdout.fileno(), min(16384, LIMIT - len(captured) + 1))
        except BlockingIOError:
            return False
        if not data:
            return True
        available = LIMIT - len(captured)
        output.write(data[:available])
        captured.extend(data[:available])
        require(len(data) <= available, 'tenant log exceeds the capture limit')


def evaluate_log(captured, slot, scheduler_info):
    lines = bytes(captured).split(b'\n')[:-1]
    answers = [line for line in lines if line.lower().lstrip().startswith(b'memcached ')]
    if len(answers) == 1:
        slot['version_line'] = answers[0].decode('ascii', errors='replace')
    require(answers == [VERSION], 'expected exactly one complete memcached 1.6.24 version line')
    patterns = {
        'provisioned': rb'cfg: provisioned 1 cores \(0 guaranteed, 1 burstable, 0 spinning\)',
        'priority': rb'cfg: task is best effort \(BE\)',
        'address': rb'addr:\s+10\.10\.1\.4',
        'control': rb'CPU (' + b'|'.join(f'{cpu:02d}'.encode()
                                       for cpu in scheduler_info['app_cpus']) +
                   rb')\| <5> started control server on port 47',
    }
    registration = {}
    for name, pattern in patterns.items():
        matches = [line for line in lines if re.search(pattern + rb'[ \t]*$', line)]
        require(len(matches) == 1, f'missing or ambiguous tenant registration marker: {name}')
        require(lines.index(matches[0]) < lines.index(VERSION), 'late tenant registration marker')
        if name != 'control':
            marker = re.search(rb'\bCPU (\d+)\|', matches[0])
            require(marker is not None and int(marker[1]) == 4,
                    'pre-registration marker was outside counted CPU 4')
        registration[name] = matches[0].decode('ascii', errors='replace')
    slot['child']['bootstrap_cpu'] = int(re.search(r'\bCPU (\d+)\|', registration['provisioned'])[1])
    slot['registration'] = registration


def launch(slot, receipt, evidence, stopped):
    name = f"slot-{slot['number']}.log"
    captured = bytearray()
    slot['log'] = dict(path=name, bytes=0, sha256=None, complete=False)
    child = None
    nonblocking = False
    unit = receipt['unit']
    with (evidence / name).open('xb', buffering=0) as output:
        try:
            guard_time(stopped)
            started = time.monotonic_ns()
            check_gate(slot, started)
            slot['start_host_ns'] = started
            child = subprocess.Popen(receipt['argv'], cwd=ROOT, env=receipt['env'],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, start_new_session=True)
            slot['popen_return_host_ns'] = time.monotonic_ns()
            slot['child'] = dict(pid=child.pid, bootstrap_cpu=None, at_spawn=None, first_runtime=None,
                                 last_runtime=None, before_cleanup=None, other_unit_pids=None,
                                 unit_clean=None, exit_observation=None)
            os.set_blocking(child.stdout.fileno(), False)
            nonblocking = True
            slot['child']['at_spawn'] = owned_child(child, unit)
            while True:
                guard_time(stopped, launch=False)
                if child_exited(child):
                    slot['exit_host_ns'] = time.monotonic_ns()
                    slot['child']['exit_observation'] = 'waitid'
                    check_gate(slot, slot['exit_host_ns'])
                    break
                check_gate(slot, time.monotonic_ns())
                observe_runtime(child, slot, unit, receipt['scheduler'],
                                receipt['software']['files']['runtime'])
                drain(child, output, captured)
                time.sleep(.005)
        finally:
            try:
                if child is not None:
                    try:
                        clean_child(child, slot, unit)
                    finally:
                        try:
                            if nonblocking:
                                slot['log']['complete'] = drain(child, output, captured)
                        finally:
                            child.stdout.close()
            finally:
                slot['log'].update(bytes=len(captured), sha256=digest(captured))
    require(slot['returncode'] == 0 and slot['log']['complete'], 'tenant failed to exit cleanly')
    evaluate_log(captured, slot, receipt['scheduler'])
    require(slot['child']['first_runtime'] is not None, 'transient exited before executable identity was verified')


def verify_config_file(folder, evidence, config):
    require(folder.resolve(strict=True) == folder and folder.samefile(evidence),
            'actor destination changed')
    recheck_file(config)


def check_phase(args, receipt, stopped, *, for_launch=True):
    guard_time(stopped, launch=for_launch)
    boot()
    require((MODULES / 'ksched').is_dir(), 'ksched module disappeared')
    check_supervisor(receipt['unit'])
    software = receipt['software']
    scheduler(args, software['files']['scheduler'], receipt['scheduler'])
    for entry in (*software['manifests'], *software['files'].values()):
        recheck_file(entry)


def drive(args, folder, evidence, receipt, user, stopped):
    if args.action == 'sentinel':
        sentinel_input(args, folder, receipt)
        anchor = time.monotonic_ns()
    else:
        source = wait_first(args, receipt['armed_host_ns'], stopped)
        receipt['worker_input'] = source
        worker_live(source, args, user, receipt['software'], initial=True)
        anchor = source['row']['host_ns']

    for slot in receipt['slots']:
        intended = anchor if args.action == 'sentinel' else anchor + slot['number'] * NSEC
        slot.update(intended_host_ns=intended, deadline_host_ns=intended + GATE)
    for slot in receipt['slots']:
        try:
            wait_slot(slot, stopped)
            check_phase(args, receipt, stopped)
            if args.action != 'sentinel':
                worker_live(receipt['worker_input'], args, user, receipt['software'])
            check_port()
            verify_config_file(folder, evidence, receipt['config'])
            if args.action != 'quiet':
                launch(slot, receipt, evidence, stopped)
            check_phase(args, receipt, stopped, for_launch=False)
            verify_config_file(folder, evidence, receipt['config'])
            if args.action != 'sentinel':
                worker_live(receipt['worker_input'], args, user, receipt['software'])
            slot['finished_host_ns'] = time.monotonic_ns()
            check_gate(slot, slot['finished_host_ns'])
            slot['ok'] = True
        except FAILURES as exc:
            slot['error'] = str(exc)
            slot['finished_host_ns'] = time.monotonic_ns()
            raise


def run(args, stopped):
    armed = time.monotonic_ns()
    require(os.geteuid() == 0, 'the actor requires root')
    with output_directory(args) as (folder, evidence):
        receipt = dict(schema_version=1, case=args.case, action=args.action, mode=args.mode,
                       boot=None, unit=None, supervisor=None, phase=None, scheduler=None, software=None,
                       config=None, argv=None, env=None, worker_input=None, preceding_actor=None,
                       worker_receipt=None, armed_host_ns=armed, finished_host_ns=None, signal=None,
                       error=None, ok=False,
                       slots=[slot_record(i + 1) for i in range(1 if args.action == 'sentinel' else 6)])
        try:
            guard_time(stopped)
            receipt['boot'] = boot()
            own = PROC / str(os.getpid())
            receipt['supervisor'] = dict(placement(own, 0), argv=proc_words(own / 'cmdline'))
            receipt['unit'] = unit_identity(args, receipt['supervisor'])
            check_supervisor(receipt['unit'])
            receipt['software'] = load_software(args)
            receipt['scheduler'] = scheduler(args, receipt['software']['files']['scheduler'])
            receipt['phase'] = host_phase()
            check_port()
            user = pwd.getpwnam('jahnke')
            require(user.pw_uid > 0 and user.pw_gid > 0, 'invalid jahnke guest UID or GID')
            with (evidence / 'runtime.config').open('xb') as config:
                config.write(CONFIG.encode())
                os.fchmod(config.fileno(), 0o644)
            _, receipt['config'] = stable_file(folder / 'runtime.config')
            receipt['argv'] = ['taskset', '-c', '4', *runtime_args(
                folder / 'runtime.config', user, 47, [str(ROOT / MEMCACHED), '-V'])]
            receipt['env'] = dict(PATH=PATH, LANG='C', DROP_PRIV_UID=str(user.pw_uid))
            drive(args, folder, evidence, receipt, user, stopped)
            guard_time(stopped, launch=False)
            receipt['ok'] = all(slot['ok'] for slot in receipt['slots'])
        except FAILURES as exc:
            receipt['error'] = str(exc)
        finally:
            receipt.update(finished_host_ns=time.monotonic_ns(), signal=stopped())
            if receipt['signal'] is not None:
                receipt['ok'] = False
            with (evidence / 'actor.json').open('x', encoding='ascii') as stream:
                json.dump(receipt, stream, indent=2)
                stream.write('\n')
        return receipt


def main(argv=None):
    args = arguments(argv)
    caught = None

    def stop(signum, _frame):
        nonlocal caught
        caught = signum

    handlers = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
    original = {signum: signal.signal(signum, stop) for signum in handlers}
    try:
        receipt = run(args, lambda: caught)
        if not receipt['ok']:
            print(receipt['error'] or f'actor interrupted by signal {receipt["signal"]}', file=sys.stderr)
        return 0 if receipt['ok'] else 1
    except FAILURES as exc:
        print(f'tenant actor failed: {exc}', file=sys.stderr)
        return 1
    finally:
        for signum, handler in original.items():
            signal.signal(signum, handler)


if __name__ == '__main__':
    sys.exit(main())

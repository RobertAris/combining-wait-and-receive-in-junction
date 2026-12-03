#!/usr/bin/env python3
"""Generate guest_regular.py from the pinned stock IAS supervisor.

Usage: worker_capture.py [SOURCE [OUTPUT]].
Specialize IAS_ARGS separately after generation.
"""

import argparse
import hashlib
from pathlib import Path


SOURCE_SHA = '51f74a520b1664d8544dac62d5f36cfcbdcfc47128e1ba509abcfbd362973412'
HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent / 'ias' / 'guest_worker.py'
OUTPUT = HERE / 'guest_regular.py'


def replace_once(source, anchor, replacement):
    if source.count(anchor) != 1:
        raise ValueError(f'expected one exact supervisor anchor: {anchor.splitlines()[0]!r}')
    return source.replace(anchor, replacement, 1)


def generate(source):
    if hashlib.sha256(source).hexdigest() != SOURCE_SHA:
        raise ValueError('guest_worker.py SHA-256 mismatch')
    result = source.decode('utf-8')
    for anchor, replacement in EDITS:
        result = replace_once(result, anchor, replacement)
    return result.encode('utf-8')


EDITS = (
    ("WORKER = 'followup/verified_compress_stream'",
     f"GUEST_WORKER_SHA = {SOURCE_SHA!r}\nWORKER = 'followup/verified_compress_stream'"),
    ("(folder.name, folder.parent.name) == ('ias', 'follow-up')",
     "folder.name in ('ias', 'junction') and folder.parent.name == 'follow-up'"),
    ('LOG_LIMIT = 512 * 1024', 'LOG_LIMIT = 512 * 1024\nEMPTY_PROC_WAIT_NS = 250_000_000'),
    ('''def nonempty_child_read(host, child, proc, name):
    result = host.read(proc / name)
    if not result and host.child_exited(child):
        raise SampleExit('waitid')
    return result''', '''class EmptyProcRead(Exception):
    def __init__(self, field):
        super().__init__(f'empty worker /proc/{field}')
        self.field = field
        self.host_ns = monotonic()


def nonempty_child_read(host, proc, name):
    result = host.read(proc / name)
    if result == '':
        raise EmptyProcRead(name)
    return result'''),
    (r"""    argv = nonempty_child_read(host, child, proc, 'cmdline').rstrip('\0').split('\0')
    require(argv == receipt['argv'], 'unexpected live worker argv')""",
     r"""    with host.regular(proc / 'cmdline') as stream:
        argv = stream.read()
    if not argv:
        raise EmptyProcRead('cmdline')
    require(argv == os.fsencode('\0'.join(receipt['argv']) + '\0'), 'unexpected live worker argv')"""),
    ("status = nonempty_child_read(host, child, proc, 'status')",
     "status = host.read(proc / 'status')"),
    ("maps = nonempty_child_read(host, child, proc, 'maps')",
     "maps = nonempty_child_read(host, proc, 'maps')"),
    ("current = verify_maps(host, proc, nonempty_child_read(host, child, proc, 'maps'),",
     "current = verify_maps(host, proc, nonempty_child_read(host, proc, 'maps'),"),
    ('''def drain(stream, log, captured):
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
    raise ValueError('oversized guest log')''', '''def log_stat(reader, path):
    opened = os.fstat(reader.fileno())
    named = path.lstat()
    require(os.path.samestat(opened, named), 'guest log pathname changed identity')
    for info in (opened, named):
        require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
                and info.st_uid == os.geteuid() and info.st_nlink == 1,
                'guest log is not a private supervisor-owned regular file')
        require(info.st_size <= LOG_LIMIT, 'oversized guest log')
    return opened


@contextmanager
def guest_log(path):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_APPEND
    with os.fdopen(os.open(path, flags, 0o600), 'wb', buffering=0) as writer:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags), 'rb', buffering=0) as reader:
            require(os.path.samestat(os.fstat(writer.fileno()), log_stat(reader, path)),
                    'guest log writer and reader have different identities')
            yield writer, reader


def drain(reader, path, captured):
    """Read through the observed size. A live regular-file EOF can grow."""
    size = log_stat(reader, path).st_size
    require(size >= len(captured), 'guest log shrank during capture')
    while len(captured) < size:
        block = os.read(reader.fileno(), min(65536, size - len(captured)))
        require(block, 'guest log reached EOF before its observed size')
        captured.extend(block)
    return log_stat(reader, path)


def archive_log(reader, path, captured):
    """Read the exact archived bytes after cleanup and check the live prefix."""
    before = log_stat(reader, path)
    reader.seek(0)
    final = bytearray()
    after = drain(reader, path, final)
    require((before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            == (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            and len(final) == after.st_size, 'guest log changed during final read')
    require(final.startswith(captured), 'guest log live prefix changed')
    return final'''),
    ('def monitor(host, child, evidence, user, log,',
     'def monitor(host, child, evidence, user, reader,'),
    ('''    startup = min(deadline, launch + STARTUP * NSEC)
    while True:''', '''    startup = min(deadline, launch + STARTUP * NSEC)
    path = evidence / 'guest.log'

    def observe_empty(exc):
        receipt['empty_proc_read'] = dict(field=exc.field, host_ns=exc.host_ns)
        require('first_verified_ready_host_ns' in receipt,
                f'{exc} before the first verified live sample')
        limit = exc.host_ns + EMPTY_PROC_WAIT_NS
        observation = None
        while True:
            now = monotonic()
            stopped = stop_requested(evidence, caught_signal)
            if stopped or now >= deadline or time.time() >= hard_guard:
                receipt['last_sample_error'] = str(exc)
                return 'requested' if stopped else 'watchdog'
            require(now < limit, f'{exc}; no terminal child state within exit observation window')
            if observation is not None:
                raise SampleExit(observation)
            try:
                child_stat(host, child, proc, receipt)
            except SampleExit as terminal:
                observation = str(terminal)
            else:
                if host.child_exited(child):
                    observation = 'waitid'
            if observation is None:
                time.sleep(max(0, min(POLL, (min(limit, deadline) - monotonic()) / NSEC,
                                      hard_guard - time.time())))

    while True:'''),
    ('        drain(child.stdout, log, captured)', '        drain(reader, path, captured)'),
    ('''                sample = live_sample(host, child, proc, receipt, registered, user)''',
     '''                try:
                    sample = live_sample(host, child, proc, receipt, registered, user)
                except EmptyProcRead as exc:
                    return observe_empty(exc)'''),
    ('''                if isinstance(exc, (FileNotFoundError, ProcessLookupError)) and host.child_exited(child):
                    observation = 'waitid'
                    break
''', ''),
    ('def supervise(host, folder, user, log,', 'def supervise(host, folder, user, writer, reader,'),
    ('stdout=subprocess.PIPE,', 'stdout=writer,'),
    ('os.set_blocking(child.stdout.fileno(), False)', 'writer.close()'),
    ('monitor(host, child, evidence, user, log,', 'monitor(host, child, evidence, user, reader,'),
    ('''                receipt['host_span_ns'] = receipt['exit_host_ns'] - receipt['launch_host_ns']
            try:
                require(drain(child.stdout, log, captured), 'guest output pipe did not reach EOF')
            except (OSError, ValueError) as exc:
                receipt['work_error'] = str(exc)
            finally:
                child.stdout.close()
                log.flush()
            collect(evidence, captured, receipt)''', '''                # The confirmation wait adds no time to work qualification.
                end = receipt['exit_host_ns']
                empty_at = receipt.get('empty_proc_read', {}).get('host_ns', end)
                receipt['host_span_ns'] = min(end, empty_at) - receipt['launch_host_ns']
            try:
                final = archive_log(reader, evidence / 'guest.log', captured)
            except (OSError, ValueError) as exc:
                receipt['work_error'] = str(exc)
            else:
                collect(evidence, final, receipt)'''),
    ('''                       host_service_sha256=HOST_SHA, reason='admission_failure', ok=False)''',
     '''                       host_service_sha256=HOST_SHA, guest_worker_sha256=GUEST_WORKER_SHA,
                       reason='admission_failure', ok=False)'''),
    ("private_output(evidence / 'guest.log') as log:", "guest_log(evidence / 'guest.log') as (writer, reader):"),
    ('supervise(host, folder, user, log, samples, receipt, caught_signal',
     'supervise(host, folder, user, writer, reader, samples, receipt,\n                              caught_signal'),
)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path, nargs='?', default=SOURCE)
    parser.add_argument('output', type=Path, nargs='?', default=OUTPUT)
    args = parser.parse_args(argv)
    try:
        result = generate(args.source.read_bytes())
        compile(result, str(args.output), 'exec')
        with args.output.open('xb') as stream:
            stream.write(result)
    except (OSError, ValueError, SyntaxError) as exc:
        parser.exit(1, f'worker_capture: {exc}\n')


if __name__ == '__main__':
    main()

"""Pinned CPU 4 TCP receive diagnostic for the reviewed core_trace module.

In the flat helper directory, the derived entry point should do:

    import core_trace as core
    import tcp_event

    tcp_event.install(core)
    a = core.arguments()
    core.run(a.id, a.lc_pid, a.lc_start_ticks, a.seconds, a.mode)

Use the core arguments RUN_ID LC_PID LC_START_TICKS SECONDS tcp. The entry
point should retain core_trace's OSError/ValueError handling. Call through
core.run for its filesystem lock, run directory, and signal handling.
`switches` and `sample` still use the original collector.

TCP rows describe receive processing on the server clock. Join only validated
runs to switches and separately verified socket epochs and endpoint captures.
The run receipt lists the two streams under records.switches and records.tcp.
TCP counts include probe_count (inside [start_ns, end_ns)) and total_probe_count.
tcp/events.jsonl retains the raw scalars and decoded header lengths and flags
alongside tcp/perf.data and tcp/decode.stdout. The write-once, root-only probe
evidence is in tcp-registration/{intent,registered,result}.json.
"""
import errno
import functools
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import types
from contextlib import contextmanager
from pathlib import Path


CORE_SHA256 = '97261a5b8a2278a9caa81c5f8246a96df9c7feb4d3a93d1e81643445277e38d7'
ELF_SHA256 = 'eaf203630148a39939924356d03314f597a54ac35ebd4148575619060d839d03'
BUILD_ID = '4fa8d042c5e27dd6ff847c16944661e6b8c87771'
OFFSET = 0x1c5288
OPERAND = bytes.fromhex('66 44 0f 38 f0 41 02')
PORT = 44141
RAW_PORT = 28076
GROUP = 'junction_rx'
FIELDS = (
    ('sport_raw', '+0(%dx)', 2),
    ('dport_raw', '+2(%dx)', 2),
    ('offraw', '+12(%dx)', 1),
    ('flags', '+13(%dx)', 1),
    ('vihl', '+0(%cx)', 1),
    ('iplen_raw', '+2(%cx)', 2),
)
TRACE_MOUNTS = ('/sys/kernel/tracing', '/sys/kernel/debug/tracing')
TRACE_LIMIT = 1 << 20
PRINTED_ROW = re.compile(r'\((?:0x)?([0-9a-fA-F]{1,16})\)\s+(.*)')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def network_word(raw):
    return int.from_bytes(raw.to_bytes(2, 'little'), 'big')


def classify(row):
    """Decode the six captured, little-endian x86 scalar header values."""
    for name, _, size in FIELDS:
        value = row.get(name)
        require(type(value) is int and 0 <= value < (1 << (8 * size)),
                f'invalid TCP probe field: {name}')
    sport, dport = network_word(row['sport_raw']), network_word(row['dport_raw'])
    vihl, offraw, flags = row['vihl'], row['offraw'], row['flags']
    ip_header_bytes = (vihl & 15) * 4
    tcp_header_bytes = (offraw >> 4) * 4
    ip_total_bytes = network_word(row['iplen_raw'])
    payload = ip_total_bytes - ip_header_bytes - tcp_header_bytes
    require(sport > 0 and dport > 0 and vihl >> 4 == 4 and ip_header_bytes >= 20
            and tcp_header_bytes >= 20 and payload >= 0, 'malformed IPv4/TCP header')
    return dict(sport=sport, dport=dport, payload=payload,
                pure_ack=(payload == 0 and flags == 0x10 and (offraw & 15) == 0),
                ip_header_bytes=ip_header_bytes, tcp_header_bytes=tcp_header_bytes,
                ip_total_bytes=ip_total_bytes, flags=flags, tcp_offset_low=offraw & 15,
                fin=bool(flags & 1), syn=bool(flags & 2), rst=bool(flags & 4),
                psh=bool(flags & 8), ack=bool(flags & 16), urg=bool(flags & 32),
                ece=bool(flags & 64), cwr=bool(flags & 128))


def verify_bytes(fd):
    elf = os.pread(fd, 20, 0)
    require(elf.startswith(b'\x7fELF\x02\x01\x01') and elf[18:20] == b'\x3e\x00',
            'TCP probe requires the pinned Linux amd64 ELF')
    actual = os.pread(fd, len(OPERAND), OFFSET)
    require(actual == OPERAND, f'wrong TCP probe bytes at {OFFSET:#x}: {actual.hex()}')
    return actual.hex(' ')


@contextmanager
def pinned_site(core, proc, ticks, lc):
    runtime = core.ROOT / core.RUNTIME
    identity = lc['exe']
    thread = lc['cpu4_kthread']
    require(core.PINS[core.RUNTIME] == ELF_SHA256 and identity['sha256'] == ELF_SHA256
            and identity['path'] == str(runtime) and lc['manifest_pin'] is None
            and lc['tgid'] == int(proc.name) and lc['process']['start_ticks'] == ticks
            and lc['argv'][13] == str(PORT) and thread['affinity'] == [4]
            and thread['cpu'] == 4, 'TCP probe requires the original CPU4 LC and cache port')
    fd = os.open(proc / 'exe', os.O_RDONLY | os.O_NONBLOCK)
    try:
        # Resolve the registration through this held descriptor. A rename of
        # the reservation pathname cannot redirect the kernel to a new inode.
        alias = f'/proc/{os.getpid()}/fd/{fd}'
        require(core.same_inode(identity, os.fstat(fd)) and os.readlink(alias) == str(runtime)
                and core.same_inode(identity, core.canonical(runtime).stat()),
                'TCP probe executable inode/path drift')
        instruction = verify_bytes(fd)
        core.stable(proc, ticks, identity)
        yield dict(path=str(runtime), fd_alias=alias, sha256=ELF_SHA256,
                   identity=identity, expected_build_id=BUILD_ID, offset=OFFSET,
                   instruction_bytes=instruction)
    finally:
        os.close(fd)


def secure(info, kind):
    require(kind(info.st_mode) and info.st_uid == 0 and not (info.st_mode & 0o022),
            'unsafe TCP trace path permissions or type')


class TraceFS:
    """Open only the secured system tracefs and append only uprobe commands."""

    def __enter__(self):
        with Path('/proc/self/mountinfo').open() as mounts:
            candidates = {}
            for line in mounts:
                left, sep, right = line.partition(' - ')
                fields = left.split()
                if sep and right.startswith('tracefs ') and fields[3] == '/':
                    candidates[fields[0]] = fields[4]
        self.path = next((p for p in TRACE_MOUNTS if p in candidates.values()), None)
        require(self.path is not None and str(Path(self.path).resolve(strict=True)) == self.path,
                'secured system tracefs mount unavailable')
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        self.fd = os.open(self.path, flags)
        try:
            secure(os.fstat(self.fd), stat.S_ISDIR)
            fdinfo = Path(f'/proc/self/fdinfo/{self.fd}').read_text()
            mount_id = re.search(r'^mnt_id:\s*(\d+)$', fdinfo, re.MULTILINE)
            require(mount_id is not None and candidates.get(mount_id[1]) == self.path,
                    'opened directory is not the verified tracefs mount')
        except BaseException:
            os.close(self.fd)
            raise
        return self

    def __exit__(self, *_):
        os.close(self.fd)

    @contextmanager
    def open_read(self, name, parent=None):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=self.fd if parent is None else parent)
        with os.fdopen(fd, 'rb') as stream:
            secure(os.fstat(stream.fileno()), stat.S_ISREG)
            yield stream

    def read(self, name, parent=None):
        with self.open_read(name, parent) as stream:
            data = stream.read(TRACE_LIMIT + 1)
        require(len(data) <= TRACE_LIMIT, f'tracefs evidence exceeds bound: {name}')
        return data.decode('ascii')

    def state(self):
        return {name: self.read(name) for name in ('uprobe_events', 'current_tracer', 'tracing_on')}

    def matching_definitions(self, alias):
        matches = []
        selector = alias.encode('ascii')
        with self.open_read('uprobe_events') as stream:
            remaining = 2 * TRACE_LIMIT
            while line := stream.readline(min(TRACE_LIMIT, remaining) + 1):
                require(len(line) <= remaining, 'tracefs catalog exceeds rollback scan bound')
                remaining -= len(line)
                require(len(line) <= TRACE_LIMIT, 'tracefs catalog line exceeds bound')
                fields = line.split(maxsplit=1)
                if fields and fields[0].partition(b':')[2] == selector:
                    matches.append(line.decode('ascii').rstrip('\n'))
                    if len(matches) == 2:
                        break
        return matches

    @contextmanager
    def open_event(self, name):
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = self.fd
        opened = []
        try:
            for part in ('events', GROUP, name):
                try:
                    fd = os.open(part, flags, dir_fd=fd)
                except FileNotFoundError:
                    yield None
                    return
                opened.append(fd)
                secure(os.fstat(fd), stat.S_ISDIR)
            yield fd
        finally:
            for fd in reversed(opened):
                os.close(fd)

    def event(self, name, files=()):
        with self.open_event(name) as fd:
            if fd is None:
                return None
            return {file: self.read(file, fd) for file in files}

    def append(self, command, *, on_write=None):
        data = command.encode('ascii')
        fd = os.open('uprobe_events', os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=self.fd)
        try:
            secure(os.fstat(fd), stat.S_ISREG)
            # A short or failed write can be ambiguous. Inspect the kernel
            # catalog before deciding whether a registration exists.
            try:
                written = os.write(fd, data)
            finally:
                if on_write is not None:
                    on_write()
            require(written == len(data), 'short tracefs command write')
        finally:
            os.close(fd)


def definitions(state, alias):
    return [line for line in state['uprobe_events'].splitlines()
            if line.split() and line.split()[0].partition(':')[2] == alias]


def event_spec(boot, run, lc, site):
    tid = lc['cpu4_kthread']['tid']
    nonce = secrets.token_hex(16)
    binding = [boot, run, lc['tgid'], lc['process']['start_ticks'],
               tid, lc['cpu4_kthread']['start_ticks'], nonce]
    name = 'rx_' + hashlib.sha256(json.dumps(binding).encode()).hexdigest()[:32]
    alias = f'{GROUP}/{name}'
    fetch = [f'{field}={source}:u{size * 8}' for field, source, size in FIELDS]
    create = ' '.join([f'p:{alias}', f'{site["fd_alias"]}:{OFFSET:#x}', *fetch]) + '\n'
    return dict(name=name, alias=alias, selector=f'{GROUP}:{name}', create=create,
                nonce=nonce, filter=f'common_pid == {tid} && dport_raw == {RAW_PORT}',
                tgid=lc['tgid'], tid=tid, start_ticks=binding[3], tid_start_ticks=binding[5],
                boot=boot, run=run, cpu=4, clock='CLOCK_MONOTONIC', site=site,
                core_sha256=CORE_SHA256)


def exact_definition(line, spec):
    actual = line.split()
    expected = spec['create'].split()
    if len(actual) != len(expected) or actual[0] != expected[0] or actual[2:] != expected[2:]:
        return False
    path, _, offset = actual[1].rpartition(':')
    return (path == spec['site']['fd_alias'] and re.fullmatch(r'0x[0-9a-fA-F]+', offset)
            is not None and int(offset, 16) == OFFSET)


def validate_format(raw, name):
    rows = {}
    for line in raw.splitlines():
        if 'field:' not in line:
            continue
        field = re.fullmatch(r'\s*field:(\w+(?: \w+)*) (\w+);\s*offset:(\d+);'
                             r'\s*size:(\d+);\s*signed:([01]);\s*', line)
        require(field is not None, 'unexpected TCP trace event format field')
        c_type, key, offset, size, signed = field.groups()
        require(key not in rows, 'duplicate TCP trace event format field')
        rows[key] = (c_type, int(offset), int(size), int(signed))
    expected = {
        'common_type': ('unsigned short', 0, 2, 0),
        'common_flags': ('unsigned char', 2, 1, 0),
        'common_preempt_count': ('unsigned char', 3, 1, 0),
        'common_pid': ('int', 4, 4, 1),
        '__probe_ip': ('unsigned long', 8, 8, 0),
    }
    offset = 16
    for key, _, size in FIELDS:
        expected[key] = (f'u{size * 8}', offset, size, 0)
        offset += size
    ident = re.search(r'^ID:\s*([1-9]\d*)$', raw, re.MULTILINE)
    require(rows == expected and f'name: {name}' in raw.splitlines()
            and ident is not None and re.search(r'^print fmt: .+', raw, re.MULTILINE),
            'unexpected TCP trace event format')
    return int(ident[1])


def proof(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
    with os.fdopen(fd, 'w') as stream:
        json.dump(value, stream, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())


def catalog_evidence(trace, alias, result, key):
    try:
        result[key] = trace.state()
    except (OSError, ValueError) as exc:
        # A full snapshot is bounded independently of the ownership lookup.
        result[f'{key}_error'] = str(exc)
        matches = trace.matching_definitions(alias)
        result[f'{key}_matches'] = matches
        return matches
    return definitions(result[key], alias)


def parse_event_id(raw):
    value = raw.strip()
    require(re.fullmatch(r'[1-9][0-9]*', value) is not None, 'invalid TCP trace event ID')
    return int(value)


def remember_created_id(trace, name, result):
    with trace.open_event(name) as fd:
        require(fd is not None, 'TCP probe creation not confirmed')
        try:
            result['created_event_id'] = parse_event_id(trace.read('id', fd))
        except OSError as exc:
            if exc.errno in (errno.EINTR, errno.EAGAIN, errno.EIO):
                # Recover ownership on the same directory for rollback. The
                # original evidence read still failed, so abort the capture.
                try:
                    result['created_event_id'] = parse_event_id(trace.read('id', fd))
                except (OSError, ValueError) as retry:
                    result['event_id_retry_error'] = str(retry)
            raise


def cleanup(trace, spec, result, close_recorders):
    try:
        close_recorders()
        result['recorders_closed'] = True
        if not result['create_write_issued'] or result.get('create_collision'):
            return
        matches = catalog_evidence(trace, spec['alias'], result, 'before_remove')
        event = trace.event(spec['name'], ('id',))
        if matches or event is not None:
            require(len(matches) == 1 and exact_definition(matches[0], spec) and event is not None,
                    'TCP probe ownership uncertain; exact registration retained')
            current_id = result['before_remove_event_id'] = parse_event_id(event['id'])
            if result.get('create_confirmed'):
                require(current_id == result.get('created_event_id'),
                        'TCP probe ownership uncertain; event ID changed or unavailable')
            # Use the kernel's own normalized location and fetch arguments in
            # the delete selector, as well as the private group/event name.
            suffix = ' '.join(matches[0].split()[1:])
            remove = result['remove'] = f'-:{spec["alias"]} {suffix}\n'
            try:
                trace.append(remove)
            except (OSError, ValueError) as exc:
                result['remove_write_error'] = str(exc)
    finally:
        matches = catalog_evidence(trace, spec['alias'], result, 'after')
        result['absent_after'] = (not matches
                                  and trace.event(spec['name']) is None)
    require(result['absent_after'], 'TCP probe registration remains after cleanup')
    for key in ('before_remove_error', 'after_error'):
        require(key not in result, result.get(key))


def observed(core, folder, seconds, receipt, interrupted, bindings, measure, meta):
    proof_dir = folder / 'tcp-registration'
    proof_dir.mkdir(mode=0o700)
    info = proof_dir.lstat()
    secure(info, stat.S_ISDIR)
    require(stat.S_IMODE(info.st_mode) == 0o700, 'TCP proof directory must be mode 0700')
    meta['proof_dir'] = proof_dir.name
    receipt['tcp_probe'] = meta
    result = dict(create_attempted=False, create_write_issued=False, recorders_closed=False)
    recorders = []
    lc = receipt['lc_start']
    proc = core.PROC / str(receipt['tgid'])
    ticks = receipt['start_ticks']

    def mark_create_write():
        result['create_write_issued'] = True

    def spawn(argv, stream, name, record):
        child = core.spawn(argv, stream, name, record)
        recorders.append((child, record))
        return child

    def close_recorders():
        pending = [(child, rec) for child, rec in recorders if child.returncode is None]
        if pending:
            core.finish(pending, True)
        require(all(child.returncode is not None for child, _ in recorders),
                'TCP recording child still owns perf resources')

    try:
        require(not interrupted(), 'trace interrupted')
        with pinned_site(core, proc, ticks, lc) as site, TraceFS() as trace:
            spec = event_spec(core.BOOT, folder.name, lc, site)
            meta.update(spec)
            before = result['before'] = trace.state()
            proof(proof_dir / 'intent.json', dict(spec=spec, tracefs=trace.path, before=before))
            require(not definitions(before, spec['alias']) and trace.event(spec['name']) is None,
                    'TCP probe name collision before creation')
            core.check_live(lc, receipt['ias_start'])
            core.guard(seconds)
            require(not interrupted(), 'trace interrupted')

            try:
                result['create_attempted'] = True
                try:
                    trace.append(spec['create'], on_write=mark_create_write)
                except (OSError, ValueError) as exc:
                    result['create_write_error'] = str(exc)
                    if (result['create_write_issued'] and isinstance(exc, OSError)
                            and exc.errno == errno.EEXIST):
                        result['create_collision'] = True
                    raise
                result['create_confirmed'] = True
                remember_created_id(trace, spec['name'], result)
                result['created'] = trace.state()
                matches = definitions(result['created'], spec['alias'])
                require(len(matches) == 1 and exact_definition(matches[0], spec),
                        'TCP probe creation not confirmed')
                event = result['event'] = trace.event(spec['name'], ('format', 'enable', 'filter', 'id'))
                require(event is not None and event['enable'].strip() == '0'
                        and event['filter'].strip() == 'none', 'TCP probe globally enabled or filtered')
                event_id = validate_format(event['format'], spec['name'])
                require(event_id == parse_event_id(event['id']) == result['created_event_id'],
                        'TCP probe event ID changed before recording')
                meta['event_id'] = event_id
                proof(proof_dir / 'registered.json', dict(spec=spec, catalog=matches[0], **event))
                bindings['record_argv'] = functools.partial(record_argv, core, spec)
                bindings['spawn'] = spawn
                measure(folder, seconds, 'tcp', receipt, interrupted)
            except BaseException as exc:
                result['capture_error'] = f'{type(exc).__name__}: {exc}'
                raise
            finally:
                bindings['spawn'] = core.spawn
                try:
                    cleanup(trace, spec, result, close_recorders)
                except Exception as exc:
                    result['cleanup_error'] = str(exc)
                    if 'capture_error' in result:
                        raise ValueError(f'{result["capture_error"]}; TCP probe cleanup: {exc}') from exc
                    raise
    except BaseException as exc:
        result['error'] = str(exc)
        raise
    finally:
        meta['registration_absent_after'] = result.get('absent_after')
        proof(proof_dir / 'result.json', result)


def record_argv(core, spec, kind, folder, gate, ready_by):
    argv = core.record_argv('switches', folder, gate, ready_by)
    if kind == 'tcp':
        event_position = argv.index('-e') + 1
        argv[event_position:event_position + 1] = [spec['selector'], '--filter', spec['filter']]
    return argv


def raw_fields(detail):
    row = PRINTED_ROW.fullmatch(detail)
    require(row is not None and int(row[1], 16) > 0, 'invalid TCP probe address')
    values = {}
    for token in row[2].split():
        name, sep, value = token.partition('=')
        require(sep and name not in values and re.fullmatch(r'(?:0x[0-9a-fA-F]+|[0-9]+)', value),
                'invalid TCP probe field token')
        values[name] = int(value, 16 if value.startswith('0x') else 10)
    require(set(values) == {name for name, _, _ in FIELDS}, 'wrong TCP probe field set')
    return int(row[1], 16), values


def summarize(core, meta, output, lines, window, bounds, lc_tid, deadline):
    counts = dict(before=0, inside=0, after=0)
    require(meta['tid'] == lc_tid, 'TCP probe TID changed')
    last = bounds[0]
    for line in lines:
        require(core.time.monotonic_ns() < deadline, 'decode inspection TTL expired')
        require(not core.LOSS.search(line), 'perf reported lost TCP events')
        if not line.strip():
            continue
        match = core.HEADER.fullmatch(line.rstrip('\n'))
        require(match is not None, 'unexpected TCP perf script row')
        pid, tid, cpu, sec, ns, event, detail = match.groups()
        pid, tid, cpu = int(pid), int(tid), int(cpu)
        stamp = int(sec) * core.NS + int(ns)
        require(cpu == 4 and last <= stamp <= bounds[1], 'wrong TCP perf CPU or clock')
        require(pid == meta['tgid'] and tid == lc_tid and event == meta['selector'],
                'wrong TCP probe event or foreground PID/TID')
        last = stamp
        ip, raw = raw_fields(detail)
        fields = classify(raw)
        require(raw['dport_raw'] == RAW_PORT and fields['dport'] == PORT, 'wrong TCP receive port')
        where = ('before' if stamp < window['start_ns'] else
                 'inside' if stamp < window['end_ns'] else 'after')
        counts[where] += 1
        row = dict(tgid=pid, tid=tid, cpu=cpu, monotonic_ns=stamp, event=event, probe_ip=ip,
                   window=where, **raw)
        row['packet'] = fields
        output.write(json.dumps(row) + '\n')
    total = sum(counts.values())
    return dict(counts, probe_count=counts['inside'], total_probe_count=total,
                observed_tids=[lc_tid] if total else [], rows='events.jsonl')


def bind(function, bindings, substitutions=None):
    """Reuse reviewed functions with private globals and exact literal edits."""
    code = function.__code__
    if substitutions:
        constants = code.co_consts
        require(all(constants.count(key) == 1 for key in substitutions),
                f'incompatible reviewed core literals in {function.__name__}')
        code = code.replace(co_consts=tuple(substitutions.get(value, value) for value in constants))
    return types.FunctionType(code, bindings, function.__name__, function.__defaults__,
                              function.__closure__)


def reviewed_source(core):
    require(hashlib.sha256(Path(core.__file__).read_bytes()).hexdigest() == CORE_SHA256,
            'TCP adapter requires the exact reviewed core_trace source')


def collect(core, folder, pid, ticks, seconds, mode, interrupted):
    """Run TCP collection from core.run, using the original collector lifecycle."""
    original = getattr(core.collect, '_tcp_original', core.collect)
    if mode != 'tcp':
        return original(folder, pid, ticks, seconds, mode, interrupted)
    reviewed_source(core)
    core.guard(seconds)
    require(sys.platform == 'linux' and os.uname().machine == 'x86_64' and sys.byteorder == 'little',
            'TCP probe requires Linux amd64')
    require(folder.parent == core.ROOT / 'followup/jtrace'
            and re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]{0,75}', folder.name)
            and type(pid) is int and pid > 1 and type(ticks) is int and ticks > 0
            and type(seconds) is int and 20 <= seconds <= 85, 'invalid bound TCP run')
    for path in (folder.parent, folder):
        secure(core.canonical(path).lstat(), stat.S_ISDIR)

    bindings = dict(core.__dict__)
    measure = bind(core.measure, bindings, {'sample': 'tcp', ('switches', 'sample'): ('switches', 'tcp')})
    decode = bind(core.decode, bindings)

    def decode_stream(stream, kind, rec, window, lc_tid, stopped):
        if kind == 'switches':
            return core.decode(stream, kind, rec, window, lc_tid, stopped)
        meta = rec['probe'] = dict(selector=state['selector'], tgid=state['tgid'], tid=state['tid'],
                                   event_id=state['event_id'], clock='CLOCK_MONOTONIC', cpu=4)

        def tcp_summary(kind, lines, window, bounds, tid, deadline):
            with (stream / 'events.jsonl').open('x') as output:
                return summarize(core, meta, output, lines, window, bounds, tid, deadline)

        bindings['summarize'] = tcp_summary
        decode(stream, kind, rec, window, lc_tid, stopped)

    state = {}

    def measure_with_probe(run, duration, kind, receipt, stopped):
        try:
            observed(core, run, duration, receipt, stopped, bindings, measure, state)
        except (KeyboardInterrupt, SystemExit) as exc:
            receipt['errors'].append(f'TCP collection interrupted: {type(exc).__name__}: {exc}')
            raise

    bindings['measure'] = measure_with_probe
    bindings['decode'] = decode_stream
    bind(original, bindings)(folder, pid, ticks, seconds, mode, interrupted)


def install(core):
    """Extend the reviewed core argument parser and dispatch TCP collection."""
    if hasattr(core.collect, '_tcp_original'):
        return
    reviewed_source(core)
    original = core.collect
    arguments = bind(core.arguments, core.__dict__,
                     {('switches', 'sample'): ('switches', 'sample', 'tcp')})

    @functools.wraps(original)
    def adapter(folder, pid, ticks, seconds, mode, interrupted):
        return collect(core, folder, pid, ticks, seconds, mode, interrupted)

    adapter._tcp_original = original
    core.collect = adapter
    core.arguments = arguments

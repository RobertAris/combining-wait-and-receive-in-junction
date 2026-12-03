"""Unprivileged fixtures for the pinned TCP probe adapter."""
import errno
import fcntl
import io
import json
import os
import stat
import tempfile
import unittest
import zlib
from contextlib import contextmanager, redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import core_trace
import tcp_event as tcp


FETCH = ('sport_raw=+0(%dx):u16 dport_raw=+2(%dx):u16 offraw=+12(%dx):u8 '
         'flags=+13(%dx):u8 vihl=+0(%cx):u8 iplen_raw=+2(%cx):u16')
OPERAND = b'\x66\x44\x0f\x38\xf0\x41\x02'
TGID, TID, TICKS = 7048, 7051, 3119
FOREIGN = 'p:uprobes/other /fixed/other:0x0000000000000010 misc=%ax:u64'
MAGIC = b'\x7fELF\x02\x01\x01' + b'\x00' * 11 + b'\x3e\x00'


def trace_format(name, event_id=776):
    return f"""name: {name}
ID: {event_id}
format:
\tfield:unsigned short common_type;\toffset:0;\tsize:2;\tsigned:0;
\tfield:unsigned char common_flags;\toffset:2;\tsize:1;\tsigned:0;
\tfield:unsigned char common_preempt_count;\toffset:3;\tsize:1;\tsigned:0;
\tfield:int common_pid;\toffset:4;\tsize:4;\tsigned:1;

\tfield:unsigned long __probe_ip;\toffset:8;\tsize:8;\tsigned:0;
\tfield:u16 sport_raw;\toffset:16;\tsize:2;\tsigned:0;
\tfield:u16 dport_raw;\toffset:18;\tsize:2;\tsigned:0;
\tfield:u8 offraw;\toffset:20;\tsize:1;\tsigned:0;
\tfield:u8 flags;\toffset:21;\tsize:1;\tsigned:0;
\tfield:u8 vihl;\toffset:22;\tsize:1;\tsigned:0;
\tfield:u16 iplen_raw;\toffset:23;\tsize:2;\tsigned:0;

print fmt: "(%lx) sport_raw=%u dport_raw=%u offraw=%u flags=%u vihl=%u iplen_raw=%u", REC->__probe_ip, REC->sport_raw, REC->dport_raw, REC->offraw, REC->flags, REC->vihl, REC->iplen_raw
"""


def perf_row(selector, stamp):
    return (f'junction_run {TGID}/{TID} [004] {stamp // core_trace.NS}.'
            f'{stamp % core_trace.NS:09d}: {selector}: (7fa80f1c5288) '
            'sport_raw=25036 dport_raw=28076 offraw=80 flags=16 vihl=69 iplen_raw=10240\n')


class TraceFixture(tcp.TraceFS):
    path = '/sys/kernel/tracing'

    def __init__(self, create_error=None, remove_error=None, initial=None, foreign_race=False,
                 global_enable=False, id_read_failures=0):
        self.catalog = [FOREIGN] + ([initial] if initial else [])
        self.create_error = create_error
        self.remove_error = remove_error
        self.foreign_race = foreign_race
        self.global_enable = global_enable
        self.event_id = 776
        self.id_read_failures = id_read_failures
        self.id_reads = []
        self.writes = []
        self.on_remove = lambda: None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    @contextmanager
    def open_read(self, name, parent=None):
        if parent is None:
            files = dict(uprobe_events='\n'.join(self.catalog) + '\n', current_tracer='nop\n',
                         tracing_on='1\n')
        else:
            if name == 'id':
                self.id_reads.append(parent)
                if self.id_read_failures:
                    self.id_read_failures -= 1
                    raise OSError(errno.EIO, 'transient event ID read failed')
            files = dict(format=trace_format(parent.name, parent.event_id),
                         id=f'{parent.event_id}\n', enable='1\n' if self.global_enable else '0\n',
                         filter='none\n')
        with io.BytesIO(files[name].encode('ascii')) as stream:
            yield stream

    @contextmanager
    def open_event(self, name):
        alias = f':junction_rx/{name} '
        if any(alias in line for line in self.catalog):
            yield SimpleNamespace(name=name, event_id=self.event_id)
        else:
            yield None

    def append(self, command, *, on_write=None):
        self.writes.append(command)
        if on_write is not None:
            on_write()
        head, location, *fetch = command.split()
        if head.startswith('p:'):
            if self.create_error == 'before':
                raise OSError('create before registration')
            path, _, offset = location.rpartition(':')
            formatted = f'{path}:0x{int(offset, 16):016x}'
            self.catalog.append(' '.join([head, formatted, *fetch]))
            if self.create_error == 'collision':
                raise OSError(errno.EEXIST, 'competing registration appeared before create')
            if self.foreign_race:
                self.catalog.append(' '.join([head, '/foreign:0x0000000000000005', *fetch]))
            if self.create_error == 'after':
                raise OSError('create after registration')
        else:
            self.on_remove()
            if self.remove_error == 'before':
                raise OSError('remove before deletion')
            self.catalog.remove(' '.join(['p:' + head[2:], location, *fetch]))
            if self.remove_error == 'after':
                raise OSError('remove after deletion')


class ProbeTests(unittest.TestCase):
    def test_exact_source_and_adapter_arguments(self):
        self.assertEqual(zlib.crc32(Path(core_trace.__file__).read_bytes()), 0x1d654f60)
        tcp.reviewed_source(core_trace)
        original = core_trace.collect
        arguments = core_trace.arguments
        with patch.object(core_trace, 'collect', original), patch.object(core_trace, 'arguments', arguments):
            tcp.install(core_trace)
            adapter = core_trace.collect
            tcp.install(core_trace)
            self.assertIs(core_trace.collect, adapter)
            self.assertIs(adapter._tcp_original, original)
            for mode in ('switches', 'sample', 'tcp'):
                parsed = core_trace.arguments(['a-safe_ID', '7048', '3119', '20', mode])
                self.assertEqual(vars(parsed), dict(id='a-safe_ID', lc_pid=7048,
                                                    lc_start_ticks=3119, seconds=20, mode=mode))
            for args in (['../unsafe', '7048', '3119', '20', 'tcp'],
                         ['run', '7048', '3119', '19', 'tcp'],
                         ['run', '7048', '3119', '20', 'unknown']):
                with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                    core_trace.arguments(args)
            with patch.object(tcp, 'collect', return_value='dispatched') as collect:
                args = (Path('/test'), TGID, TICKS, 20, 'tcp', lambda: False)
                self.assertEqual(adapter(*args), 'dispatched')
                collect.assert_called_once_with(core_trace, *args)

    def test_existing_mode_delegates(self):
        folder = Path('/test')
        stop = lambda: False
        received = []

        def original(*args):
            received.append(args)
            return 'unchanged'

        with patch.object(core_trace, 'collect', original):
            self.assertEqual(tcp.collect(core_trace, folder, TGID, TICKS, 20, 'sample', stop),
                             'unchanged')
        self.assertEqual(received, [(folder, TGID, TICKS, 20, 'sample', stop)])

    def test_operand_bytes_and_elf(self):
        with tempfile.TemporaryFile() as binary:
            fd = binary.fileno()
            os.pwrite(fd, MAGIC, 0)
            os.pwrite(fd, OPERAND, 0x1c5288)
            self.assertEqual(tcp.verify_bytes(fd), '66 44 0f 38 f0 41 02')
            os.pwrite(fd, b'\x40', 0x1c5288 + 5)
            with self.assertRaisesRegex(ValueError, 'wrong TCP probe bytes'):
                tcp.verify_bytes(fd)
            os.pwrite(fd, OPERAND, 0x1c5288)
            os.pwrite(fd, b'\x03', 18)
            with self.assertRaisesRegex(ValueError, 'amd64 ELF'):
                tcp.verify_bytes(fd)

    def test_original_pin_port_and_epoch_required(self):
        for change in ('sha256', 'path', 'manifest_pin', 'port', 'ticks', 'affinity'):
            lc = host_lc(core_trace.ROOT)
            if change == 'sha256':
                lc['exe']['sha256'] = '0' * 64
            if change == 'path':
                lc['exe']['path'] += '.replacement'
            if change == 'manifest_pin':
                lc['manifest_pin'] = {}
            if change == 'port':
                lc['argv'][13] = '44142'
            if change == 'ticks':
                lc['process']['start_ticks'] += 1
            if change == 'affinity':
                lc['cpu4_kthread']['affinity'] = [3, 4]
            with self.subTest(change=change), patch.object(tcp.os, 'open') as open_fd:
                with self.assertRaisesRegex(ValueError, 'original CPU4 LC'):
                    with tcp.pinned_site(core_trace, Path(f'/proc/{TGID}'), TICKS, lc):
                        self.fail('unexpected verified site')
                open_fd.assert_not_called()

    def test_generated_spec_filter_and_format(self):
        spec = tcp.event_spec(core_trace.BOOT, 'rs-01', host_lc(core_trace.ROOT), site_info())
        self.assertRegex(spec['alias'], r'^junction_rx/rx_[0-9a-f]{32}$')
        self.assertEqual(spec['create'], f'p:{spec["alias"]} /proc/100/fd/9:0x1c5288 {FETCH}\n')
        self.assertNotIn('payload', spec['create'])
        self.assertNotEqual(
            tcp.event_spec(core_trace.BOOT, 'rs-01', host_lc(core_trace.ROOT), site_info())['alias'],
            spec['alias'])
        self.assertEqual(spec['filter'], 'common_pid == 7051 && dport_raw == 28076')
        folder, gate = Path('/trace/tcp'), Path('/trace/window.json')
        original = core_trace.record_argv('switches', folder, gate, 11)
        tcp_argv = tcp.record_argv(core_trace, spec, 'tcp', folder, gate, 11)
        self.assertEqual(tcp.record_argv(core_trace, spec, 'switches', folder, gate, 11), original)
        self.assertEqual(tcp_argv, original[:11] + [spec['selector'], '--filter', spec['filter']]
                         + original[12:])
        raw = trace_format(spec['name'])
        self.assertEqual(tcp.validate_format(raw, spec['name']), 776)
        for bad in (raw.replace('offset:23', 'offset:24'),
                    raw.replace('field:u16 sport_raw', 'field:s16 sport_raw'),
                    raw.replace('common_pid', 'foreign_pid'),
                    raw.replace('flags;', 'offraw;')):
            with self.assertRaises(ValueError):
                tcp.validate_format(bad, spec['name'])

    def test_scalar_endianness_and_flags(self):
        row = dict(sport_raw=0x61cc, dport_raw=0x6dac, offraw=0x50, flags=0x10,
                   vihl=0x46, iplen_raw=0x2c00)
        ack = tcp.classify(row)
        self.assertEqual((ack['sport'], ack['dport'], ack['payload'], ack['pure_ack']),
                         (52321, 44141, 0, True))
        for flags in (0x11, 0x12, 0x14, 0x18, 0x50, 0x90):
            result = tcp.classify(dict(row, flags=flags))
            self.assertFalse(result['pure_ack'])
            self.assertTrue(result['ack'])
        self.assertEqual(tcp.classify(dict(row, offraw=0x80, iplen_raw=0x4100))['payload'], 9)
        with self.assertRaises(ValueError):
            tcp.classify(dict(row, flags=True))

    def test_decode_raw_bounds_loss_and_zero(self):
        scale = core_trace.NS
        window = dict(start_ns=2 * scale, end_ns=3 * scale)
        selector = 'junction_rx:rx_t'
        meta = dict(tgid=TGID, tid=TID, selector=selector)

        def parse(lines):
            output = io.StringIO()
            counts = tcp.summarize(core_trace, meta, output, lines, window, (scale, 4 * scale),
                                   TID, core_trace.time.monotonic_ns() + scale)
            return counts, [json.loads(row) for row in output.getvalue().splitlines()]

        sample = perf_row(selector, 2 * scale)
        counts, rows = parse([perf_row(selector, 2 * scale - 1), sample,
                              perf_row(selector, 3 * scale)])
        self.assertEqual((counts['before'], counts['probe_count'], counts['after'],
                          counts['total_probe_count']), (1, 1, 1, 3))
        self.assertEqual([row['window'] for row in rows], ['before', 'inside', 'after'])
        self.assertEqual(rows[1]['packet']['payload'], 0)
        self.assertEqual(rows[1]['monotonic_ns'], 2 * scale)
        self.assertEqual(rows[1]['dport_raw'], 28076)
        counts, rows = parse([])
        self.assertEqual((counts['probe_count'], counts['observed_tids'], rows), (0, [], []))
        for bad in (
            sample.replace('[004]', '[003]'),
            sample.replace('/7051', '/7052'),
            sample.replace('7048/', '7047/'),
            sample.replace('junction_rx:', 'bogus:'),
            sample.replace('dport_raw=28076', 'dport_raw=44141'),
            sample.replace('flags=16 ', ''),
            sample.replace('flags=16', 'flags=16 flags=16'),
            sample.replace('flags=16', 'flags=0xfff'),
            sample.replace('flags=16', 'flags=16 extra=0'),
            sample.replace('2.000000000', '12.000000000'),
            perf_row(selector, 2 * scale - 1),
            'PERF_RECORD_LOST_SAMPLES 3\n',
            'Warning: lost 3 chunks\n',
        ):
            if bad == perf_row(selector, 2 * scale - 1):
                lines = [sample, bad]
            else:
                lines = [bad]
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse(lines)

    def test_rollback_catalog_scan_has_a_total_bound(self):
        import io
        from contextlib import nullcontext
        trace = tcp.TraceFS.__new__(tcp.TraceFS)
        stream = io.BytesIO(b"p:other/a aa\n" * 128)
        with patch.object(tcp, 'TRACE_LIMIT', 64), patch.object(trace, 'open_read', return_value=nullcontext(stream)):
            with self.assertRaisesRegex(ValueError, 'rollback scan bound'):
                trace.matching_definitions('junction_rx/test')
            self.assertLessEqual(stream.tell(), 129)

    def test_append_control_flags_and_no_truncate(self):
        trace = tcp.TraceFS()
        trace.fd = 29
        with patch.object(tcp.os, 'open', return_value=30) as opened, \
                patch.object(tcp.os, 'fstat', return_value=SimpleNamespace(st_mode=stat.S_IFREG | 0o644,
                                                                          st_uid=0)), \
                patch.object(tcp.os, 'write', return_value=2) as write, \
                patch.object(tcp.os, 'close') as close:
            trace.append('x\n')
        opened.assert_called_once_with('uprobe_events',
                                      os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK,
                                      dir_fd=29)
        write.assert_called_once_with(30, b'x\n')
        close.assert_called_once_with(30)


def host_lc(root):
    process = dict(start_ticks=TICKS)
    thread = dict(tid=TID, start_ticks=TICKS + 1, affinity=[4], cpu=4)
    return dict(tgid=TGID, process=process, manifest_pin=None, cpu4_kthread=thread,
                exe=dict(path=str(root / core_trace.RUNTIME), sha256=tcp.ELF_SHA256),
                argv=[''] * 13 + ['44141'], threads=[thread], memcached={}, config='lc')


def site_info():
    return dict(fd_alias='/proc/100/fd/9')


class SimulatedClock:
    ns = 100 * core_trace.NS

    def monotonic_ns(self):
        return self.ns

    def time_ns(self):
        return self.ns

    def time(self):
        return self.ns / core_trace.NS

    def sleep(self, seconds):
        self.ns += round(seconds * core_trace.NS)


class MockPerf:
    def __init__(self, clock, trace, fail=None, loss=False, zero=False):
        self.clock, self.trace, self.fail, self.loss, self.zero = clock, trace, fail, loss, zero
        self.children = []
        self.signals = []
        self.trace.on_remove = self.check_closed

    def check_closed(self):
        if any(child.returncode is None for child in self.children):
            raise AssertionError('removed an event before perf FDs closed')

    def spawn(self, argv, folder, name, record):
        record.update(argv=argv, spawned_ns=self.clock.ns,
                      stdout=f'{name}.stdout', stderr=f'{name}.stderr')
        (folder / record['stdout']).touch()
        (folder / record['stderr']).touch()
        kind = folder.name
        if name == 'record' and kind == 'tcp' and self.fail:
            raise self.fail
        child = SimpleNamespace(pid=200 + len(self.children), folder=folder, name=name, returncode=None)
        record['pid'] = child.pid
        if name == 'record':
            self.mark(child, 'ready', self.clock.ns)
            (folder / 'perf.data').write_text('fake perf data')
        else:
            self.assert_decode_after_remove()
            window = json.loads((folder.parent / 'window.json').read_text())
            point = window['start_ns']
            if kind == 'switches':
                line = (f'swapper 0/0 [004] {point // core_trace.NS}.'
                        f'{point % core_trace.NS:09d}: sched:sched_switch: '
                        'prev_pid=0 prev_state=R ==> next_comm=junction_run next_pid=7051\n')
            else:
                selector = self.trace.writes[0].split()[0][2:].replace('/', ':')
                line = '' if self.zero else perf_row(selector, point)
            (folder / record['stdout']).write_text(line)
            if self.loss and kind == 'tcp':
                (folder / record['stderr']).write_text('Warning: lost 3 chunks\n')
        self.children.append(child)

        def wait(timeout):
            child.returncode = -9 if (child.pid, 9) in self.signals else 0
            return child.returncode

        child.wait = wait
        return child

    def assert_decode_after_remove(self):
        if self.trace.catalog != [FOREIGN]:
            raise AssertionError('decode started before owned event was removed')

    def mark(self, child, name, stamp):
        (child.folder / f'{name}.json').write_text(json.dumps(dict(pid=child.pid + 1000,
                                                                 monotonic_ns=stamp)))

    def exited(self, child):
        if child.name == 'record':
            gate = child.folder.parent / 'window.json'
            if not gate.exists():
                return None
            window = json.loads(gate.read_text())
            if self.clock.ns >= window['start_ns'] and not (child.folder / 'trace-start.json').exists():
                self.mark(child, 'trace-start', self.clock.ns)
            if self.clock.ns < window['end_ns']:
                return None
            self.mark(child, 'trace-end', self.clock.ns)
        return SimpleNamespace(si_code=os.CLD_EXITED, si_status=0)

    def signal(self, child, signal):
        self.signals.append((child.pid, int(signal)))


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.folder = self.root / 'followup/jtrace/rs-01'
        self.folder.mkdir(parents=True)
        self.clock = SimulatedClock()
        self.lc = host_lc(self.root)
        self.guard_calls = []
        ias = dict(tgid=90, argv=['ias'], exe={'path': 'ias'}, process={'start_ticks': 3})

        @contextmanager
        def site(core, proc, ticks, lc):
            self.assertIs(lc, self.lc)
            self.assertEqual((proc.name, ticks), (str(TGID), TICKS))
            yield site_info()

        self.patch(tcp, 'TraceFS', None)
        self.patch(tcp, 'pinned_site', site)
        self.patch(tcp, 'secure', lambda info, kind: kind(info.st_mode))
        self.patch(tcp, 'sys', SimpleNamespace(platform='linux', byteorder='little'))
        self.patch(tcp.os, 'uname', lambda: SimpleNamespace(machine='x86_64'))
        self.patch(tcp.secrets, 'token_hex', lambda n: 'c' * (2 * n))
        self.patch(core_trace, 'ROOT', self.root)
        self.patch(core_trace, 'time', self.clock)
        self.patch(core_trace, 'guard', lambda seconds: self.guard_calls.append(seconds))
        self.patch(core_trace, 'foreground', lambda proc, ticks, folder, suffix: self.lc)
        self.patch(core_trace, 'scheduler', lambda folder, suffix: ias)
        self.patch(core_trace, 'check_live', lambda lc, iok: None)
        self.patch(core_trace, 'scan_cpu4', lambda lc, cursor: {})
        self.patch(core_trace, 'collect', core_trace.collect)
        self.patch(core_trace, 'arguments', core_trace.arguments)
        tcp.install(core_trace)

    def patch(self, obj, name, value):
        ctx = patch.object(obj, name, value)
        self.addCleanup(ctx.stop)
        return ctx.start()

    def recorder(self, trace, **options):
        perf = MockPerf(self.clock, trace, **options)
        self.patch(tcp, 'TraceFS', lambda: trace)
        self.patch(core_trace, 'spawn', perf.spawn)
        self.patch(core_trace, 'exited', perf.exited)
        self.patch(core_trace, 'group_signal', perf.signal)
        return perf

    def collect(self):
        core_trace.collect(self.folder, TGID, TICKS, 20, 'tcp', lambda: False)

    def read(self, relative):
        return json.loads((self.folder / relative).read_text())

    def test_measure_decode_and_private_proof(self):
        trace = TraceFixture()
        perf = self.recorder(trace)
        self.collect()
        receipt = self.read('receipt.json')
        state = self.read('tcp-registration/result.json')
        self.assertTrue(receipt['ok'])
        self.assertTrue(state['recorders_closed'])
        self.assertTrue(state['absent_after'])
        self.assertEqual(state['before'], state['after'])
        self.assertEqual(len(trace.writes), 2)
        self.assertEqual(len(perf.children), 4)
        self.assertEqual(self.guard_calls, [20, 20])
        self.assertEqual(stat.S_IMODE((self.folder / 'tcp-registration').stat().st_mode), 0o700)
        for name in ('intent.json', 'registered.json', 'result.json'):
            path = self.folder / 'tcp-registration' / name
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o400)
            with self.assertRaises(FileExistsError):
                tcp.proof(path, {})
        switches = receipt['records']['switches']
        event = receipt['records']['tcp']
        self.assertEqual(switches['counts']['inside'], 1)
        self.assertEqual(event['counts']['probe_count'], 1)
        self.assertEqual(event['probe']['event_id'], 776)
        self.assertEqual(event['loss_indications'], 0)
        self.assertIn('comm,pid,tid,cpu,time,event,trace', event['decode']['argv'])
        raw = self.read('tcp/events.jsonl')
        self.assertEqual(raw['packet']['sport'], 52321)
        self.assertTrue(raw['packet']['pure_ack'])
        self.assertEqual(raw['tid'], TID)

    def test_core_run_takes_original_lock_before_tcp_collection(self):
        trace = TraceFixture()
        self.recorder(trace)
        self.folder = self.folder.with_name('via-run')

        def root_directory(fd):
            return SimpleNamespace(st_uid=0, st_mode=os.fstat(fd).st_mode)

        self.patch(core_trace, 'os', SimpleNamespace(
            open=os.open, close=os.close, fstat=root_directory, O_RDONLY=os.O_RDONLY,
            O_DIRECTORY=os.O_DIRECTORY, O_NOFOLLOW=os.O_NOFOLLOW, CLD_EXITED=os.CLD_EXITED))
        args = core_trace.arguments([self.folder.name, str(TGID), str(TICKS), '20', 'tcp'])
        fd = os.open(self.folder.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                core_trace.run(args.id, args.lc_pid, args.lc_start_ticks, args.seconds, args.mode)
            self.assertEqual(trace.writes, [])
            self.assertFalse(self.folder.exists())
        finally:
            os.close(fd)
        core_trace.run(args.id, args.lc_pid, args.lc_start_ticks, args.seconds, args.mode)
        self.assertTrue(self.read('receipt.json')['ok'])
        self.assertEqual(trace.catalog, [FOREIGN])

    def test_partial_recording_cleanup_before_delete(self):
        trace = TraceFixture()
        perf = self.recorder(trace, fail=OSError('second recording launch failed'))
        with self.assertRaisesRegex(ValueError, 'second recording launch failed'):
            self.collect()
        self.assertEqual(perf.signals, [(200, 15), (200, 9)])
        self.assertEqual(trace.catalog, [FOREIGN])
        self.assertEqual(self.read('receipt.json')['records']['switches']['record']['exit'], -9)
        self.assertTrue(self.read('tcp-registration/result.json')['absent_after'])

    def test_transient_created_id_read_preserves_error_and_rolls_back(self):
        trace = TraceFixture(id_read_failures=1)
        perf = self.recorder(trace)
        with self.assertRaisesRegex(ValueError, 'transient event ID read failed'):
            self.collect()
        result = self.read('tcp-registration/result.json')
        self.assertEqual(len(trace.id_reads), 3)
        self.assertIs(trace.id_reads[0], trace.id_reads[1])
        self.assertEqual(result['created_event_id'], result['before_remove_event_id'])
        self.assertIn('transient event ID read failed', result['capture_error'])
        self.assertNotIn('cleanup_error', result)
        self.assertTrue(result['absent_after'])
        self.assertEqual(len(trace.writes), 2)
        self.assertEqual(trace.catalog, [FOREIGN])
        self.assertEqual(perf.children, [])

    def test_failed_created_id_retry_keeps_unproven_registration(self):
        trace = TraceFixture(id_read_failures=2)
        perf = self.recorder(trace)
        with self.assertRaisesRegex(ValueError, 'event ID changed or unavailable'):
            self.collect()
        result = self.read('tcp-registration/result.json')
        self.assertEqual(len(trace.id_reads), 3)
        self.assertIs(trace.id_reads[0], trace.id_reads[1])
        self.assertNotIn('created_event_id', result)
        self.assertIn('transient event ID read failed', result['event_id_retry_error'])
        self.assertFalse(result['absent_after'])
        self.assertEqual(len(trace.writes), 1)
        self.assertEqual(len(trace.catalog), 2)
        self.assertEqual(trace.catalog[0], FOREIGN)
        self.assertEqual(perf.children, [])

    def test_recording_exception_still_reaps_and_removes(self):
        trace = TraceFixture()
        perf = self.recorder(trace, fail=KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            self.collect()
        self.assertEqual(perf.signals, [(200, 15), (200, 9)])
        self.assertEqual(trace.catalog, [FOREIGN])
        self.assertFalse(self.read('receipt.json')['ok'])
        self.assertTrue(self.read('tcp-registration/result.json')['absent_after'])

    def test_no_delete_if_recording_child_not_reaped(self):
        trace = TraceFixture()
        self.recorder(trace, fail=OSError('second recording launch failed'))
        self.patch(core_trace, 'finish', lambda children, abort: None)
        with self.assertRaisesRegex(ValueError, 'recording child still owns perf resources'):
            self.collect()
        result = self.read('tcp-registration/result.json')
        self.assertEqual(len(trace.writes), 1)
        self.assertIn('second recording launch failed', result['capture_error'])
        self.assertFalse(result['recorders_closed'])
        self.assertFalse(result['absent_after'])

    def test_preexisting_collision_no_delete(self):
        spec = tcp.event_spec(core_trace.BOOT, self.folder.name, self.lc, site_info())
        collision = spec['create'].strip()
        trace = TraceFixture(initial=collision)
        self.recorder(trace)
        with self.assertRaisesRegex(ValueError, 'name collision'):
            self.collect()
        self.assertEqual(trace.catalog, [FOREIGN, collision])
        self.assertEqual(trace.writes, [])
        self.assertTrue((self.folder / 'tcp-registration/result.json').exists())

    def test_create_time_collision_no_delete(self):
        trace = TraceFixture(create_error='collision')
        perf = self.recorder(trace)
        with self.assertRaisesRegex(ValueError, 'competing registration appeared'):
            self.collect()
        result = self.read('tcp-registration/result.json')
        spec = self.read('tcp-registration/intent.json')['spec']
        self.assertTrue(result['create_collision'])
        self.assertTrue(result['recorders_closed'])
        self.assertFalse(result['absent_after'])
        self.assertEqual(trace.writes, [spec['create']])
        self.assertEqual(len(trace.catalog), 2)
        self.assertTrue(tcp.exact_definition(trace.catalog[1], spec))
        self.assertEqual(perf.children, [])

    def test_pre_write_failure_retains_identical_competing_registration(self):
        trace = TraceFixture()
        trace.fd = object()
        perf = self.recorder(trace)
        spec = tcp.event_spec(core_trace.BOOT, self.folder.name, self.lc, site_info())
        competing = spec['create'].strip()
        real_open = os.open

        def fail_control_open(path, *args, **kwargs):
            if path == 'uprobe_events' and kwargs.get('dir_fd') is trace.fd:
                trace.catalog.append(competing)
                raise PermissionError(errno.EACCES, 'tracefs control open failed')
            return real_open(path, *args, **kwargs)

        with patch.object(trace, 'append', wraps=super(TraceFixture, trace).append) as append, \
                patch.object(tcp.os, 'open', side_effect=fail_control_open), \
                self.assertRaisesRegex(ValueError, 'tracefs control open failed'):
            self.collect()

        append.assert_called_once()
        self.assertEqual(append.call_args.args, (spec['create'],))
        result = self.read('tcp-registration/result.json')
        self.assertTrue(result['create_attempted'])
        self.assertFalse(result['create_write_issued'])
        self.assertEqual(tcp.definitions(result['before'], spec['alias']), [])
        self.assertEqual(tcp.definitions(result['after'], spec['alias']), [competing])
        self.assertFalse(result['absent_after'])
        self.assertTrue(result['recorders_closed'])
        self.assertNotIn('remove', result)
        self.assertNotIn('cleanup_error', result)
        self.assertEqual(trace.catalog, [FOREIGN, competing])
        self.assertEqual(perf.children, [])

    def test_replacement_with_identical_definition_and_new_id_no_delete(self):
        trace = TraceFixture()
        perf = self.recorder(trace)

        def spawn(argv, folder, name, record):
            if folder.name == 'tcp' and name == 'record':
                definition = trace.catalog.pop()
                trace.event_id = 777
                trace.catalog.append(definition)
            return perf.spawn(argv, folder, name, record)

        self.patch(core_trace, 'spawn', spawn)
        with self.assertRaisesRegex(ValueError, 'ownership uncertain; event ID changed'):
            self.collect()
        registered = self.read('tcp-registration/registered.json')
        result = self.read('tcp-registration/result.json')
        self.assertEqual(result['created_event_id'], 776)
        self.assertEqual(result['before_remove_event_id'], 777)
        self.assertFalse(result['absent_after'])
        self.assertTrue(result['recorders_closed'])
        self.assertEqual(trace.writes, [registered['spec']['create']])
        self.assertEqual(trace.catalog, [FOREIGN, registered['catalog']])

    def test_catalog_limit_crossed_by_creation_still_removes_owned_probe(self):
        trace = TraceFixture()
        perf = self.recorder(trace)
        spec = tcp.event_spec(core_trace.BOOT, self.folder.name, self.lc, site_info())
        self.patch(tcp, 'TRACE_LIMIT', len(FOREIGN) + 1 + len(spec['create']))
        with self.assertRaisesRegex(ValueError, 'tracefs evidence exceeds bound: uprobe_events'):
            self.collect()
        result = self.read('tcp-registration/result.json')
        self.assertEqual(len(trace.writes), 2)
        self.assertEqual(trace.catalog, [FOREIGN])
        self.assertEqual(result['created_event_id'], result['before_remove_event_id'])
        self.assertIn('evidence exceeds bound', result['before_remove_error'])
        matches = result['before_remove_matches']
        self.assertEqual(len(matches), 1)
        self.assertTrue(tcp.exact_definition(matches[0], spec))
        self.assertTrue(result['absent_after'])
        self.assertEqual(result['before'], result['after'])
        self.assertEqual(perf.children, [])

    def test_oversized_after_snapshot_still_proves_probe_absent(self):
        trace = TraceFixture()
        perf = self.recorder(trace)
        other_probes = [FOREIGN.replace('/other ', f'/other_{i} ') for i in range(40)]

        def add_unrelated_probes():
            perf.check_closed()
            trace.catalog.extend(other_probes)

        trace.on_remove = add_unrelated_probes
        self.patch(tcp, 'TRACE_LIMIT', 2048)
        with self.assertRaisesRegex(ValueError, 'tracefs evidence exceeds bound: uprobe_events'):
            self.collect()
        result = self.read('tcp-registration/result.json')
        self.assertNotIn('capture_error', result)
        self.assertIn('before_remove', result)
        self.assertIn('evidence exceeds bound', result['after_error'])
        self.assertEqual(result['after_matches'], [])
        self.assertTrue(result['absent_after'])
        self.assertEqual(trace.catalog, [FOREIGN, *other_probes])

    def test_ambiguous_create_and_remove_use_catalog(self):
        trace = TraceFixture(create_error='after', remove_error='after')
        perf = self.recorder(trace)
        with self.assertRaisesRegex(ValueError, 'create after registration'):
            self.collect()
        result = self.read('tcp-registration/result.json')
        self.assertTrue(result['create_write_issued'])
        self.assertIn('create after', result['create_write_error'])
        self.assertIn('remove after', result['remove_write_error'])
        self.assertTrue(result['absent_after'])
        self.assertEqual(trace.catalog, [FOREIGN])
        self.assertEqual(perf.children, [])

    def test_create_error_before_registration_skips_delete(self):
        trace = TraceFixture(create_error='before')
        self.recorder(trace)
        with self.assertRaisesRegex(ValueError, 'create before registration'):
            self.collect()
        self.assertEqual(len(trace.writes), 1)
        self.assertTrue(self.read('tcp-registration/result.json')['absent_after'])

    def test_nonunique_registration_retained(self):
        trace = TraceFixture(foreign_race=True)
        self.recorder(trace)
        with self.assertRaisesRegex(ValueError, 'ownership uncertain'):
            self.collect()
        self.assertEqual(len(trace.writes), 1)
        self.assertFalse(self.read('tcp-registration/result.json')['absent_after'])

    def test_remove_error_leaves_exact_receipt(self):
        trace = TraceFixture(remove_error='before', global_enable=True)
        perf = self.recorder(trace)
        with self.assertRaisesRegex(ValueError, 'registration remains'):
            self.collect()
        result = self.read('tcp-registration/result.json')
        self.assertEqual(result['event']['enable'], '1\n')
        self.assertFalse(result['absent_after'])
        self.assertIn('remove before', result['remove_write_error'])
        self.assertEqual(perf.children, [])

    def test_loss_rejected_with_raw_files(self):
        trace = TraceFixture()
        self.recorder(trace, loss=True)
        with self.assertRaisesRegex(ValueError, 'perf loss indication in tcp/decode.stderr'):
            self.collect()
        self.assertIn('lost 3 chunks', (self.folder / 'tcp/decode.stderr').read_text())
        self.assertIn('sport_raw', (self.folder / 'tcp/decode.stdout').read_text())
        self.assertTrue(self.read('tcp-registration/result.json')['absent_after'])

    def test_zero_events_valid(self):
        trace = TraceFixture()
        self.recorder(trace, zero=True)
        self.collect()
        self.assertEqual(self.read('receipt.json')['records']['tcp']['counts']['probe_count'], 0)
        self.assertEqual((self.folder / 'tcp/events.jsonl').read_text(), '')


if __name__ == '__main__':
    unittest.main()

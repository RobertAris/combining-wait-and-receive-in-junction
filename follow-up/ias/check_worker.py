#!/usr/bin/env python3
"""Offline supervisor fixtures and one real subprocess pipe check."""
from contextlib import ExitStack
import hashlib
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
import guest_worker as worker


SERVICE = Path(__file__).resolve().parent.parent / 'burst' / 'host_service.py'
REGISTERED = b"""[  0.000381] CPU 00| <5> cfg: provisioned 1 cores (0 guaranteed, 1 burstable, 0 spinning)
[  0.000384] CPU 00| <5> cfg: task is best effort (BE)
[  0.091239] CPU 00| <5>   addr:	10.10.1.3
[  0.155963] CPU 04| <5> started control server on port 46
"""
SUMMARY = b'verified_compress version=1 zlibVersion=1.3 completed_units=3\n'
CSV = (worker.CSV_HEADER + '\n'
       '1796256000000000000,5000,0,0,0\n'
       '1796256000010000000,6000,1,65536,4200\n'
       '1796256002000000000,7000,3,196608,12600\n').encode()


def file(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def stat_line(pid, *, parent=1, group=1, session=1, ticks=1385, cpu=0, user=21):
    fields = ['0'] * 50
    fields[0] = 'S'
    for index, value in ((1, parent), (2, group), (3, session), (11, user), (12, 8),
                         (19, ticks), (36, cpu)):
        fields[index] = str(value)
    return f'{pid} (name with ) spaces) ' + ' '.join(fields) + '\n'


class Fixture:
    SCHED = 3583
    CHILD = 4785
    START = 1_000_000_000_000

    def __init__(self, root, mocks):
        self.host = worker.load_host(Path(worker.__file__))
        self.root = self.host.ROOT = root / 'server'
        self.host.PROC = root / 'proc'
        self.host.MODULES = root / 'modules'
        (self.host.MODULES / 'ksched').mkdir(parents=True)
        self.host.LAUNCH_AT = 10_000
        self.host.STOP_AT = 10_900
        self.ns = self.START
        self.wall_base = 9_990
        self.events = []
        self.timeline = []
        self.exited = False
        self.reaped = False
        self.returncode = None
        self.exit_status = 0
        self.caught = None
        self.uid = os.getuid() or 501
        self.gid = os.getgid() or 5201
        self.boot = file(self.host.PROC / 'sys/kernel/random/boot_id', self.host.BOOT.encode())
        self.argv = [str(self.root / self.host.IOKERNEL), *worker.IAS_ARGS]
        self.io = file(self.root / self.host.IOKERNEL, b'fake iokernel')
        self.runtime = file(self.root / self.host.RUNTIME, b'fake Junction')
        original = file(self.root / 'followup/verified_compress', b'original fake ELF')
        self.worker = file(self.root / worker.WORKER, b'fake stream guest ELF')
        self.zlib = file(root / 'distro/libz.so.1.3', b'fake distro zlib')
        self.alias = self.zlib.with_name('libz.so.1')
        self.alias.symlink_to(self.zlib)
        file(self.root / 'baseline/install/bin/ld.so', b'fake loader')
        file(self.root / 'baseline/install/lib/libc.so.6', b'fake libc')
        self.manifest = self.root / 'followup/software.json'
        self.manifest.write_text(json.dumps({str(p): sha(p)
                                            for p in (self.io, self.runtime, original)}))
        self.extra = self.root / 'followup/ias-software.json'
        self.extra.write_text(json.dumps({str(p): sha(p) for p in
                                         (self.worker, self.alias, self.zlib)}))
        self.phase_addresses = [{'ifname': self.host.NIC, 'addr_info': []}]
        self.host.output = lambda argv: dict(argv=argv, exit=0,
                                             output=json.dumps(self.phase_addresses))
        self.scheduler = self.host.PROC / str(self.SCHED)
        self.proc = self.host.PROC / str(self.CHILD)
        self.affinity = {0: {0}, self.SCHED: {3}, self.SCHED + 1: {2}, self.CHILD: {4}}
        file(self.scheduler / 'stat', stat_line(self.SCHED, cpu=3).encode())
        (self.scheduler / 'exe').symlink_to(self.io)
        for pid in (self.SCHED, self.SCHED + 1):
            (self.scheduler / 'task' / str(pid)).mkdir(parents=True)
        self.set_argv(self.scheduler, self.argv)
        self.user = types.SimpleNamespace(pw_uid=self.uid, pw_gid=self.gid)
        self.run_id = 'synthetic'
        self.map_case = 'valid'
        self.bad_child_argv = False
        self.bad_group = False

        mocks.enter_context(patch.object(worker, 'ZLIB',
                                         re.compile(re.escape(str(self.alias)) + r'(?:\.3)?')))
        mocks.enter_context(patch.object(worker.time, 'monotonic_ns', lambda: self.ns))
        mocks.enter_context(patch.object(worker.time, 'monotonic', lambda: self.ns / worker.NSEC))
        mocks.enter_context(patch.object(worker.time, 'time', self.wall))
        mocks.enter_context(patch.object(worker.time, 'sleep', self.advance))
        mocks.enter_context(patch.object(worker.os, 'sched_getaffinity',
                                         self.affinity.__getitem__, create=True))
        mocks.enter_context(patch.object(worker.os, 'waitid', self.waitid, create=True))
        mocks.enter_context(patch.object(worker.os, 'killpg', self.killpg))
        # The Mac has no /proc/self/fd. All fixture writes stay in the temp dir.
        mocks.enter_context(patch.object(worker, 'evidence_directory', lambda _fd: self.folder))
        mocks.enter_context(patch.object(worker.pwd, 'getpwnam', return_value=self.user))

    @property
    def folder(self):
        return self.root / 'followup/ias' / self.run_id

    @property
    def work(self):
        return self.folder / 'work.csv'

    def wall(self):
        return self.wall_base + (self.ns - self.START) / worker.NSEC

    def advance(self, seconds):
        self.ns += round(seconds * worker.NSEC)
        while self.timeline and self.ns - self.START >= self.timeline[0][0]:
            self.timeline.pop(0)[1]()

    def at(self, seconds, action):
        self.timeline.append((round(seconds * worker.NSEC), action))
        self.timeline.sort(key=lambda event: event[0])

    def set_argv(self, proc, argv):
        file(proc / 'cmdline', ('\0'.join(argv) + '\0').encode())

    def row(self, start, backing, displayed=None):
        span = f'{start:x}-{start + 4096:x}'
        info = backing.stat()
        target = self.proc / 'map_files' / span
        target.parent.mkdir(exist_ok=True)
        target.unlink(missing_ok=True)
        target.symlink_to(backing)
        return (f'{span} r-xp 00001000 {os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}'
                f' {info.st_ino} {displayed or backing}\n')

    @property
    def zlib_map_file(self):
        start = self.host.GUEST_START + 8192
        return self.proc / 'map_files' / f'{start:x}-{start + 4096:x}'

    def link_guest_path(self, path):
        link = self.proc / 'root' / path.relative_to('/')
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(path)

    def maps(self, case):
        start = self.host.GUEST_START
        result = f'{start:x}-{start + 4096:x} ---p 00000000 00:00 0\n'
        worker_image = self.worker
        zlib = self.zlib
        guest_start = start
        if case == 'host_only':
            guest_start += 1 << 36
        if case == 'wrong_inode':
            zlib = file(self.zlib.parent / 'fake-libz.so.1.3', self.zlib.read_bytes())
        if case == 'wrong_hash':
            self.zlib.write_bytes(b'wrong zlib bytes')
        if case == 'no_reservation':
            result = ''
        result += self.row(guest_start + 4096, worker_image)
        result += self.row(guest_start + 8192, zlib, self.zlib)
        if case == 'host_runtime':
            result += self.row(guest_start + 12288, self.runtime)
        file(self.proc / 'maps', result.encode())

    def spawn(self, argv, **kwargs):
        assert kwargs['start_new_session'] and kwargs['cwd'] == self.root
        assert kwargs['stderr'] == worker.subprocess.STDOUT
        assert kwargs['stdout'] == worker.subprocess.PIPE
        assert kwargs['stdin'] == worker.subprocess.DEVNULL
        assert kwargs['env'] == dict(PATH='/usr/sbin:/usr/bin:/sbin:/bin', LANG='C',
                                     DROP_PRIV_UID=str(self.uid))
        assert argv[-4:] == ['--', str(self.worker), '2', '-']
        assert argv[-5] == '--port=46'
        assert f'--gid={self.gid}' in argv and f'--uid={self.uid}' in argv
        self.events.append(('spawn', self.ns))
        fields = dict(parent=os.getpid(), group=self.CHILD + int(self.bad_group),
                      session=self.CHILD, cpu=4)
        file(self.proc / 'stat', stat_line(self.CHILD, **fields).encode())
        self.set_argv(self.proc, [*argv, 'extra'] if self.bad_child_argv else argv)
        (self.proc / 'exe').symlink_to(self.runtime)
        ids = '\t'.join([str(self.uid)] * 4)
        file(self.proc / 'status', f'Uid:\t{ids}\nGid:\t{ids}\n'.encode())
        self.maps(self.map_case)
        pipe, self.writer = os.pipe()
        return types.SimpleNamespace(pid=self.CHILD, stdout=os.fdopen(pipe, 'rb'),
                                     returncode=None, wait=self.wait)

    def waitid(self, which, pid, flags):
        assert which == os.P_PID and pid == self.CHILD and not self.reaped
        assert flags == os.WEXITED | os.WNOHANG | os.WNOWAIT
        assert self.events[0][0] == 'spawn'
        return object() if self.exited else None

    def killpg(self, pid, sig):
        assert pid == self.CHILD and not self.reaped
        self.events.append(('signal', sig, self.ns))
        if sig == signal.SIGKILL and not self.exited:
            self.exit_status = -sig
            self.exited = True
        if sig == signal.SIGKILL and self.writer is not None:
            os.close(self.writer)
            self.writer = None

    def wait(self, *, timeout):
        assert timeout == 2 and self.exited and not self.reaped
        self.events.append(('reap', self.ns))
        self.child.returncode = self.exit_status
        self.reaped = True
        return self.exit_status

    def register(self):
        self.emit(REGISTERED)

    def emit(self, data):
        assert os.write(self.writer, data) == len(data)

    def complete(self, data=CSV, summary=SUMMARY, code=0, diagnostic=b''):
        self.emit(data + summary + diagnostic)
        os.close(self.writer)
        self.writer = None
        self.exit_status = code
        self.exited = True

    def run(self):
        def spawn(*args, **kwargs):
            self.child = self.spawn(*args, **kwargs)
            return self.child

        with patch.object(worker.subprocess, 'Popen', spawn):
            # Test the privileged gate separately. The attempts here use only
            # this user's disposable directory and synthetic process backend.
            with patch.object(worker, 'guard_host',
                              lambda host, seconds: worker.launch_window(host, seconds)):
                return worker.run(self.host, self.run_id, 2, lambda: self.caught)


class Checks(unittest.TestCase):
    def setUp(self):
        self.mocks = ExitStack()
        self.addCleanup(self.mocks.close)
        root = Path(self.mocks.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.case = Fixture(root, self.mocks)

    def test_arguments(self):
        self.assertEqual(worker.arguments(['b1-run_2', '2']), ('b1-run_2', 2))
        self.assertEqual(worker.arguments(['b', '30']), ('b', 30))
        for args in (['../a', '2'], ['-a', '2'], ['a', '01'], ['a', '1'], ['a', '31'],
                     ['a', '2', '--uid=0'], ['a/b', '2']):
            with self.subTest(args=args), patch('sys.stderr', new=io.StringIO()):
                with self.assertRaises(SystemExit):
                    worker.arguments(args)

    def test_source_identity(self):
        adjacent = Path(self.case.root.parent) / 'guest_worker.py'
        adjacent.touch()
        copy = file(adjacent.with_name('host_service.py'), SERVICE.read_bytes())
        self.assertEqual(worker.load_host(adjacent).BOOT, self.case.host.BOOT)
        copy.write_bytes(b'raise AssertionError("unverified bytes ran")\n')
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            worker.load_host(adjacent)
        copy.unlink()
        copy.symlink_to(SERVICE)
        with self.assertRaises(OSError):
            worker.load_host(adjacent)

    def test_boot_root_affinity_and_cutoffs(self):
        case = self.case
        with patch.object(worker.os, 'geteuid', return_value=501):
            with self.assertRaisesRegex(ValueError, 'requires root'):
                worker.guard_host(case.host, 2)
        with patch.object(worker.os, 'geteuid', return_value=0):
            worker.guard_host(case.host, 2)
            case.affinity[0] = {0, 4}
            with self.assertRaisesRegex(ValueError, 'CPU 0'):
                worker.guard_host(case.host, 2)
            case.boot.write_text('wrong boot')
            with self.assertRaisesRegex(ValueError, 'wrong server boot'):
                worker.guard_host(case.host, 2)
        case.wall_base = case.host.LAUNCH_AT
        with self.assertRaisesRegex(ValueError, 'launch window'):
            case.run()
        self.assertFalse(case.folder.exists())
        self.assertEqual(case.events, [])

    def test_late_cutoff_at_spawn(self):
        case = self.case
        def late(_folder, _caught):
            case.wall_base = case.host.LAUNCH_AT
            return False
        with patch.object(worker, 'stop_requested', late):
            result = case.run()
        self.assertIn('launch window', result['error'])
        self.assertEqual(case.events, [])

    def test_stop_before_spawn(self):
        self.case.caught = signal.SIGTERM
        result = self.case.run()
        self.assertIn('stopped before spawn', result['error'])
        self.assertEqual(result['signal'], signal.SIGTERM)
        self.assertEqual(self.case.events, [])

    def test_wrong_scheduler(self):
        case = self.case
        case.set_argv(case.scheduler, [str(case.io), 'ias', '2,3,4,5'])
        self.assertIn('wrong live IAS scheduler argv', case.run()['error'])
        self.assertEqual(case.events, [])

    def test_wrong_affinity(self):
        self.case.affinity[self.case.SCHED + 1] = {2, 4}
        self.assertIn('wrong IAS thread affinity', self.case.run()['error'])
        self.assertEqual(self.case.events, [])

    def test_guest_ip_already_on_host(self):
        self.case.phase_addresses[0]['addr_info'] = [dict(local='10.10.1.3', family='inet')]
        self.assertIn('held by the host', self.case.run()['error'])
        self.assertEqual(self.case.events, [])

    def test_slot_occupied(self):
        case = self.case
        case.set_argv(case.proc, [str(case.runtime), 'other.config', '--port=46', '--'])
        self.assertIn('occupies', case.run()['error'])
        self.assertEqual(case.events, [])

    def test_wrong_software(self):
        case = self.case
        case.worker.write_bytes(b'incorrect worker')
        result = case.run()
        self.assertIn('staged SHA mismatch', result['error'])
        self.assertEqual(case.events, [])
        self.assertEqual(json.loads((case.folder / 'receipt.json').read_text()), result)

    def test_missing_zlib_pin(self):
        self.case.extra.unlink()
        result = self.case.run()
        self.assertIn('ias-software.json', result['error'])
        self.assertEqual(self.case.events, [])

    def test_prior_manifest_pin(self):
        case = self.case
        staged = json.loads(case.manifest.read_text())
        staged[str(case.zlib)] = sha(case.zlib)
        case.manifest.write_text(json.dumps(staged))
        merged, receipt = worker.software(case.host)
        self.assertEqual(len(receipt['manifests']), 2)
        self.assertEqual(merged, staged | json.loads(case.extra.read_text()))
        self.assertEqual(receipt['files']['zlib']['sha256'], sha(case.zlib))
        extra = json.loads(case.extra.read_text())
        for path in (case.runtime, case.zlib):
            with self.subTest(path=path):
                case.extra.write_text(json.dumps(extra | {str(path): '0' * 64}))
                with self.assertRaisesRegex(ValueError, 'requires only|conflicts'):
                    worker.software(case.host)

    def test_paths_and_slot_lock(self):
        case = self.case
        with worker.fresh_attempt(case.root, case.run_id):
            with self.assertRaisesRegex(ValueError, 'slot is busy'):
                with worker.fresh_attempt(case.root, 'second'):
                    self.fail('occupied slot was acquired')
        with self.assertRaises(FileExistsError):
            case.run()
        case.run_id = 'link'
        case.folder.symlink_to(case.root / 'followup')
        with self.assertRaises(FileExistsError):
            case.run()
        self.assertEqual(case.events, [])

    def cleaned(self, result):
        case = self.case
        self.assertEqual([event[0] for event in case.events], ['spawn', 'signal', 'signal', 'reap'])
        self.assertEqual([event[1] for event in case.events[1:3]], [signal.SIGTERM, signal.SIGKILL])
        self.assertEqual(case.events[0][1], result['launch_host_ns'])
        self.assertLessEqual(result['exit_host_ns'], result['cleanup_finished_host_ns'])
        self.assertEqual(result['cleanup_finished_host_ns'], case.events[-1][1])
        self.assertEqual(json.loads((case.folder / 'state.json').read_text()), result)

    def test_registration_arrival_and_completed_work(self):
        case = self.case
        case.at(.05, case.register)
        case.at(2.1, lambda: case.emit(CSV[:90]))
        case.at(2.15, lambda: case.complete(CSV[90:], diagnostic=b'Junction exit\n'))
        result = case.run()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['work']['units'], 3)
        self.assertEqual(result['work']['verified_bytes'], 196608)
        self.assertEqual(result['work']['guest_sample_span_ns'], 2_000_000_000)
        self.assertEqual(result['work']['zlib_version'], '1.3')
        self.assertLess(result['launch_host_ns'], result['first_verified_ready_host_ns'])
        self.assertLess(result['last_live_host_ns'], result['exit_host_ns'])
        self.assertEqual(result['host_span_ns'], 2_150_000_000)
        self.assertEqual(result['mapped']['zlib']['sha256'], sha(case.zlib))
        self.assertEqual(result['mapped']['worker']['sha256'], sha(case.worker))
        self.assertEqual(result['child']['start_ticks'], 1385)
        self.assertEqual(result['scheduler']['app_cpu'], 4)
        rows = [json.loads(line) for line in (case.folder / 'samples.jsonl').read_text().splitlines()]
        self.assertTrue(all(row['worker']['cpu'] == 4 and row['cpus'] == [4] for row in rows))
        self.assertEqual((case.folder / 'runtime.config').read_text(), worker.CONFIG)
        self.assertEqual(case.work.read_bytes(), CSV)
        self.assertEqual(result['output']['sha256'], result['work']['sha256'])
        self.assertEqual(result['output']['sha256'], sha(case.work))
        self.assertEqual(result['guest_log']['sha256'], sha(case.folder / 'guest.log'))
        self.assertEqual(case.work.stat().st_uid, os.geteuid())
        self.assertEqual(case.work.stat().st_mode & 0o777, 0o600)
        self.assertFalse((case.folder / 'guest').exists())
        self.cleaned(result)

    def test_transplanted_csv_from_longer_lifetime(self):
        case = self.case
        case.at(.05, case.register)
        case.at(.1, case.complete)
        result = case.run()
        self.assertFalse(result['ok'], result)
        self.assertEqual(result['first_verified_ready_host_ns'], result['last_live_host_ns'])
        self.assertIn('launch-through-exit bound', result['work_error'])
        self.assertEqual(case.work.read_bytes(), CSV)
        self.cleaned(result)

    def assert_unverified(self, expected):
        case = self.case
        case.at(.05, case.register)
        case.at(.1, case.complete)
        result = case.run()
        self.assertFalse(result['ok'])
        self.assertIn(expected, result['last_sample_error'])
        self.assertNotIn('first_verified_ready_host_ns', result)
        self.cleaned(result)

    def test_host_only_mappings(self):
        self.case.map_case = 'host_only'
        self.assert_unverified('missing guest executable worker or zlib mapping')

    def test_zlib_wrong_inode(self):
        self.case.map_case = 'wrong_inode'
        self.assert_unverified('wrong guest zlib backing inode')

    def test_zlib_wrong_hash(self):
        self.case.map_case = 'wrong_hash'
        self.assert_unverified('wrong guest zlib backing SHA')

    def test_no_guest_reservation(self):
        self.case.map_case = 'no_reservation'
        self.assert_unverified('reservation is absent')

    def test_runtime_in_guest_reservation(self):
        self.case.map_case = 'host_runtime'
        self.assert_unverified('host runtime inside guest reservation')

    def test_wrong_child_argv(self):
        self.case.bad_child_argv = True
        self.assert_unverified('unexpected live worker argv')

    def test_wrong_child_group(self):
        self.case.bad_group = True
        self.assert_unverified('unexpected child parent, session or process group')

    def test_changed_mapping_after_verification(self):
        case = self.case
        case.at(.05, case.register)
        case.at(.1, lambda: case.maps('host_only'))
        result = case.run()
        self.assertTrue(result['first_verified_ready_host_ns'])
        self.assertFalse(result['ok'])
        self.assertEqual(result['reason'], 'live_verification_failed')
        self.cleaned(result)

    def exit_during_map_read(self, fault, data=CSV):
        case = self.case
        case.at(.05, case.register)
        original_read = case.host.read

        def read(path):
            if path == case.proc / 'maps' and case.ns == case.START + 2_000_000_000:
                case.complete(data)
                if fault == 'wrong_inode':
                    case.maps('wrong_inode')
                elif fault == 'empty':
                    return ''
                else:
                    raise FileNotFoundError(path)
            return original_read(path)

        with patch.object(case.host, 'read', read):
            return case.run()

    def test_wrong_identity_racing_with_exit(self):
        result = self.exit_during_map_read('wrong_inode')
        self.assertFalse(result['ok'])
        self.assertIn('wrong guest zlib backing inode', result['error'])
        self.assertEqual(result['returncode'], 0)
        self.assertEqual(result['work']['units'], 3)
        self.cleaned(result)

    def test_proc_disappearance_racing_with_exit(self):
        result = self.exit_during_map_read('missing')
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['exit_observation'], 'waitid')
        self.assertEqual(result['host_span_ns'], 2_000_000_000)
        self.cleaned(result)

    def test_proc_disappearance_does_not_extend_elapsed_bound(self):
        data = CSV.replace(b'1796256002000000000', b'1796256002040000000')
        result = self.exit_during_map_read('missing', data)
        self.assertFalse(result['ok'], result)
        self.assertEqual(result['host_span_ns'], 2_000_000_000)
        self.assertIn('launch-through-exit bound', result['work_error'])
        self.assertEqual(self.case.work.read_bytes(), data)
        self.cleaned(result)

    def test_empty_proc_read_records_exit_immediately(self):
        result = self.exit_during_map_read('empty')
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['exit_observation'], 'waitid')
        self.assertEqual(result['host_span_ns'], 2_000_000_000)
        self.cleaned(result)

    def test_map_files_inode_mismatch_racing_with_exit(self):
        case = self.case
        case.link_guest_path(case.alias)
        wrong = file(case.zlib.with_name('other-libz'), case.zlib.read_bytes())

        def replace_mapping():
            # The new row and its pathname still identify the pinned inode.
            maps = case.proc / 'maps'
            maps.write_text(maps.read_text().replace(str(case.zlib), str(case.alias)))
            case.zlib_map_file.unlink()
            case.zlib_map_file.symlink_to(wrong)

        original_identity = case.host.file_identity

        def read_identity(path, expected=None):
            try:
                return original_identity(path, expected)
            except ValueError:
                if path == case.zlib_map_file:
                    case.complete()
                raise

        case.at(.05, case.register)
        case.at(2, replace_mapping)
        with patch.object(case.host, 'file_identity', read_identity):
            result = case.run()
        self.assertFalse(result['ok'], result)
        self.assertEqual(result['reason'], 'live_verification_failed')
        self.assertIn('backing file device/inode changed', result['error'])
        self.assertIn('/map_files/', result['error'])
        self.assertEqual(result['returncode'], 0)
        self.assertEqual(result['work']['units'], 3)
        self.cleaned(result)

    def test_map_files_permission_fallback(self):
        case = self.case
        case.link_guest_path(case.zlib)
        original_identity = case.host.file_identity

        def read_identity(path, expected=None):
            if path == case.zlib_map_file:
                raise PermissionError(path)
            return original_identity(path, expected)

        case.at(.05, case.register)
        case.at(2.1, case.complete)
        with patch.object(case.host, 'file_identity', read_identity):
            result = case.run()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['mapped']['zlib']['inode'], case.zlib.stat().st_ino)
        self.cleaned(result)

    def test_registered_cpu_must_be_four(self):
        case = self.case
        for cpus, last in (({0, 4}, 4), ({4}, 0)):
            with self.subTest(cpus=cpus, last=last):
                case.run_id = f'placement-{last}'
                case.exited = case.reaped = False
                case.events.clear()
                case.ns = case.START
                case.affinity[case.CHILD] = cpus
                case.at(.05, case.register)
                case.at(.05, lambda: file(case.proc / 'stat', stat_line(
                    case.CHILD, parent=os.getpid(), group=case.CHILD, session=case.CHILD,
                    cpu=last).encode()))
                (case.proc / 'exe').unlink(missing_ok=True)
                (case.proc / 'cmdline').unlink(missing_ok=True)
                result = case.run()
                self.assertFalse(result['ok'])
                self.assertIn('affinity' if last == 4 else 'last_cpu', result['error'])
                self.assertEqual((case.folder / 'samples.jsonl').read_bytes(), b'')
                self.cleaned(result)

    def test_host_file_without_stdout_is_rejected(self):
        case = self.case
        case.at(.05, case.register)
        case.at(2.1, lambda: file(case.folder / 'guest/work.csv', CSV))
        case.at(2.15, lambda: case.complete(b''))
        result = case.run()
        self.assertFalse(result['ok'])
        self.assertIn('stdout CSV header', result['work_error'])
        self.assertFalse(case.work.exists())
        self.cleaned(result)

    def test_startup_failure(self):
        self.case.at(.05, lambda: self.case.complete(b'', b'', 9))
        result = self.case.run()
        self.assertEqual(result['returncode'], 9)
        self.assertIn('stdout CSV header', result['work_error'])
        self.assertFalse(self.case.work.exists())
        self.assertFalse(result['ok'])
        self.cleaned(result)

    def test_malformed_work_and_bad_exit(self):
        case = self.case
        case.at(.05, case.register)
        malformed = CSV.replace(b'196608', b'196609')
        case.at(.1, lambda: case.complete(malformed, SUMMARY, 3))
        result = case.run()
        self.assertIn('status 3', result['error'])
        self.assertIn('invalid verified unit accounting', result['work_error'])
        self.assertEqual(case.work.read_bytes(), malformed)
        self.cleaned(result)

    def test_startup_timeout(self):
        result = self.case.run()
        self.assertEqual(result['reason'], 'startup_timeout')
        self.assertEqual(result['returncode'], -signal.SIGKILL)
        self.assertLessEqual(result['host_span_ns'], 12_000_000_000)
        self.cleaned(result)

    def test_runtime_watchdog(self):
        self.case.at(.05, self.case.register)
        result = self.case.run()
        self.assertEqual(result['reason'], 'watchdog')
        self.assertLessEqual(result['host_span_ns'], 14_000_000_000)
        self.cleaned(result)

    def test_hard_wall_cutoff(self):
        case = self.case
        case.at(.05, case.register)
        case.at(.10, lambda: setattr(case, 'wall_base', case.host.STOP_AT - worker.CLEANUP))
        result = case.run()
        self.assertEqual(result['reason'], 'watchdog')
        self.assertLess(case.wall(), case.host.STOP_AT)
        self.cleaned(result)

    def test_signal_stop(self):
        self.case.at(.05, self.case.register)
        self.case.at(.1, lambda: setattr(self.case, 'caught', signal.SIGHUP))
        result = self.case.run()
        self.assertEqual(result['reason'], 'requested')
        self.assertEqual(result['signal'], signal.SIGHUP)
        self.cleaned(result)

    def test_sentinel_stop(self):
        self.case.at(.05, self.case.register)
        self.case.at(.1, lambda: (self.case.folder / 'STOP').touch())
        result = self.case.run()
        self.assertEqual(result['reason'], 'requested')
        self.assertIsNone(result['signal'])
        self.cleaned(result)

    def test_work_contract(self):
        for invalid in (b'', CSV[:-1], CSV.replace(b'5000,0,0,0', b'5000,1,65536,23'),
                        CSV.replace(b',7000,3,', b',4000,3,'),
                        CSV.replace(b'1796256002000000000', b'1796256001999999999'),
                        CSV.replace(b',4200\n', b',999999\n'),
                        CSV.replace(b',4200\n', b',1\n'),
                        CSV.replace(b',6000,1,', b',5000,1,').replace(b',7000,3,', b',5000,3,')):
            with self.subTest(data=invalid), self.assertRaises(ValueError):
                worker.parse_work(invalid, 2, 2_100_000_000)

    def test_elapsed_tolerance_boundary(self):
        # For this exact host span the allowance is 2,050,000 ns.
        host_span = 2_100_000_000
        at_bound = CSV.replace(b'1796256002000000000', b'1796256002102050000')
        worker.parse_work(at_bound, 2, host_span)
        with self.assertRaisesRegex(ValueError, 'launch-through-exit bound'):
            worker.parse_work(at_bound.replace(b'2102050000', b'2102050001'), 2, host_span)


class StreamChecks(unittest.TestCase):
    def test_reject_corrupted_or_ambiguous_stream(self):
        split = CSV.index(b'179625600001')
        for payload in (CSV + CSV + SUMMARY, CSV + SUMMARY * 2,
                        CSV + SUMMARY.replace(b'units=3', b'units=4'),
                        CSV + SUMMARY.rstrip(b'\n'), CSV[:-1] + SUMMARY,
                        CSV[:split] + b'interleaved diagnostic\n' + CSV[split:] + SUMMARY,
                        CSV + SUMMARY + CSV[split:], SUMMARY + CSV,
                        CSV + b'broken,8000,4,262144,15000\n' + SUMMARY):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as folder:
                result = dict(seconds=2, host_span_ns=2_150_000_000)
                worker.collect(Path(folder), payload, result)
                self.assertIn('work_error', result)
                self.assertNotIn('work', result)

    def test_real_child_stdout_and_stderr(self):
        program = (
            'import os, sys, time\n'
            'assert sys.argv[1:] == ["2", "-"]\n'
            'time.sleep(2)\n'
            f'os.write(1, {CSV!r})\n'
            'os.close(1)\n'
            f'os.write(2, {SUMMARY!r})\n'
        )
        with tempfile.TemporaryDirectory() as folder, io.BytesIO() as log:
            start = worker.monotonic()
            with subprocess.Popen([sys.executable, '-c', program, '2', '-'],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  start_new_session=True) as child:
                try:
                    self.assertEqual(child.wait(timeout=4), 0)
                finally:
                    if child.returncode is None:
                        child.kill()
                host_span = worker.monotonic() - start
                os.set_blocking(child.stdout.fileno(), False)
                captured = bytearray()
                self.assertTrue(worker.drain(child.stdout, log, captured))
            result = dict(seconds=2, host_span_ns=host_span)
            worker.collect(Path(folder), captured, result)
            self.assertEqual(log.getvalue(), CSV + SUMMARY)
            self.assertEqual((Path(folder) / 'work.csv').read_bytes(), CSV)
            self.assertEqual(result['work']['units'], 3)


if __name__ == '__main__':
    unittest.main()

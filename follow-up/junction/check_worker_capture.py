#!/usr/bin/env python3
"""Offline regular-file and procfs regressions using the stock IAS fixtures."""

import ast
from contextlib import ExitStack, redirect_stderr
import fcntl
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
import worker_capture as generator


def load(name, path, source):
    module = types.ModuleType(name)
    module.__file__ = str(path)
    exec(compile(source, str(path), 'exec'), module.__dict__)
    return module


SOURCE = generator.SOURCE.read_bytes()
REGULAR = generator.generate(SOURCE)
stock = load('guest_worker', generator.SOURCE, SOURCE)
fixture_path = generator.SOURCE.with_name('check_worker.py')
with patch.dict(sys.modules, guest_worker=stock):
    fixtures = load('ias_fixtures', fixture_path, fixture_path.read_bytes())


class GenerationChecks(unittest.TestCase):
    def test_digest_and_exact_anchors(self):
        with self.assertRaisesRegex(ValueError, 'SHA-256 mismatch'):
            generator.generate(SOURCE + b'\n')
        for text in ('missing', 'anchor anchor'):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, 'exact supervisor anchor'):
                generator.replace_once(text, 'anchor', 'replacement')

    def test_deterministic_compilable_stock_output(self):
        with tempfile.TemporaryDirectory() as root:
            output = Path(root) / 'guest_regular.py'
            generator.main([str(generator.SOURCE), str(output)])
            self.assertEqual(output.read_bytes(), REGULAR)
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                generator.main([str(generator.SOURCE), str(output)])
            self.assertEqual(output.read_bytes(), REGULAR)

        regular = load('guest_regular', generator.OUTPUT, REGULAR)
        self.assertEqual(regular.GUEST_WORKER_SHA, generator.SOURCE_SHA)
        self.assertEqual(regular.IAS_ARGS, stock.IAS_ARGS)
        self.assertEqual(REGULAR.count(b'\nIAS_ARGS = '), 1)
        self.assertEqual((regular.CONFIG, regular.WORKER, regular.HOST_SHA),
                         (stock.CONFIG, stock.WORKER, stock.HOST_SHA))
        unchanged = {'arguments', 'guard_host', 'launch_window', 'launch_spec', 'software',
                     'scheduler', 'child_stat', 'verify_maps', 'parse_work', 'collect'}

        def definitions(source):
            return {node.name: ast.dump(node) for node in ast.parse(source).body
                    if isinstance(node, ast.FunctionDef) and node.name in unchanged}

        self.assertEqual(definitions(REGULAR), definitions(SOURCE))


class RegularFixture(fixtures.Fixture):
    @property
    def log(self):
        return self.folder / 'guest.log'

    def spawn(self, argv, *, env, cwd, stdin, stdout, stderr, start_new_session):
        worker = fixtures.worker
        assert cwd == self.root and start_new_session
        assert stdin == worker.subprocess.DEVNULL and stderr == worker.subprocess.STDOUT
        assert (argv, env) == worker.launch_spec(self.host, self.folder, 2, self.user)
        info = os.fstat(stdout.fileno())
        assert stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
        assert stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
        assert os.path.samestat(info, self.log.stat())
        flags = fcntl.fcntl(stdout.fileno(), fcntl.F_GETFL)
        assert flags & os.O_ACCMODE == os.O_WRONLY and flags & os.O_APPEND
        self.writer = os.dup(stdout.fileno())
        self.events.append(('spawn', self.ns))
        self.proc_marker('S', group=self.CHILD + int(self.bad_group))
        self.set_argv(self.proc, [*argv, 'extra'] if self.bad_child_argv else argv)
        (self.proc / 'exe').symlink_to(self.runtime)
        ids = '\t'.join([str(self.uid)] * 4)
        fixtures.file(self.proc / 'status', f'Uid:\t{ids}\nGid:\t{ids}\n'.encode())
        self.maps(self.map_case)
        return types.SimpleNamespace(pid=self.CHILD, returncode=None, wait=self.wait)

    def proc_marker(self, state, *, group=None):
        line = fixtures.stat_line(self.CHILD, parent=os.getpid(),
                                  group=self.CHILD if group is None else group,
                                  session=self.CHILD, cpu=4)
        fixtures.file(self.proc / 'stat', line.replace(') S ', f') {state} ').encode())


class CaptureChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        resources = ExitStack()
        cls.addClassCleanup(resources.close)
        root = Path(resources.enter_context(tempfile.TemporaryDirectory())).resolve()
        path = fixtures.file(root / 'follow-up/junction/guest_regular.py', REGULAR)
        fixtures.file(root / 'follow-up/burst/host_service.py', fixtures.SERVICE.read_bytes())
        cls.worker = load('guest_regular', path, REGULAR)
        resources.enter_context(patch.object(fixtures, 'worker', cls.worker))

    def setUp(self):
        mocks = ExitStack()
        self.addCleanup(mocks.close)
        root = Path(mocks.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.case = RegularFixture(root, mocks)

    cleaned = fixtures.Checks.cleaned
    exit_during_map_read = fixtures.Checks.exit_during_map_read
    test_stock_valid_capture = fixtures.Checks.test_registration_arrival_and_completed_work
    test_wrong_mapping_racing_exit = fixtures.Checks.test_wrong_identity_racing_with_exit
    test_wrong_backing_file_racing_exit = fixtures.Checks.test_map_files_inode_mismatch_racing_with_exit
    test_wrong_sampled_cpu_or_affinity = fixtures.Checks.test_registered_cpu_must_be_four
    test_stock_host_file_is_insufficient = fixtures.Checks.test_host_file_without_stdout_is_rejected

    def read_at(self, field, seconds, change):
        case = self.case
        regular = case.host.regular

        def observe(path):
            if path == case.proc / field and case.ns == case.START + round(seconds * self.worker.NSEC):
                return io.BytesIO(change())
            return regular(path)

        return patch.object(case.host, 'regular', observe)

    def check_interrupted_sample(self, result, field, seconds=2):
        at = self.case.START + round(seconds * self.worker.NSEC)
        self.assertEqual(result['empty_proc_read'], dict(field=field, host_ns=at))
        rows = [json.loads(line) for line in (self.case.folder / 'samples.jsonl').read_text().splitlines()]
        self.assertEqual(rows[-1]['host_ns'], result['last_live_host_ns'])
        self.assertTrue(all(row['host_ns'] < at for row in rows))
        return at

    def test_live_empty_never_retries_a_live_sample(self):
        case = self.case
        case.at(.05, case.register)
        with self.read_at('cmdline', 2, lambda: b''):
            result = case.run()
        at = self.check_interrupted_sample(result, 'cmdline')
        self.assertEqual(result['reason'], 'live_verification_failed')
        self.assertIn('empty worker /proc/cmdline', result['last_sample_error'])
        self.assertIn('no terminal child state', result['error'])
        self.assertGreater(case.events[1][2] - at, 0)
        self.assertLess(case.events[1][2] - at, self.worker.NSEC // 2)
        self.assertFalse(result['ok'])
        self.cleaned(result)

    def test_empty_before_first_verified_sample_fails_without_wait(self):
        self.case.at(.05, self.case.register)
        with self.read_at('maps', .05, lambda: b''):
            result = self.case.run()
        self.assertEqual(result['reason'], 'live_verification_failed')
        self.assertIn('before the first verified live sample', result['error'])
        self.assertEqual(self.case.events[1][2], self.case.START + 50_000_000)

    def run_terminal_empty(self, field, *, code=0, data=fixtures.CSV, summary=fixtures.SUMMARY,
                           proc_only=False):
        case = self.case
        case.at(.05, case.register)

        def finish():
            case.complete(data, summary, code)
            if proc_only:
                case.proc_marker('Z')

        waitid = case.host.child_exited
        def wait_after_signal(child):
            return any(event[0] == 'signal' for event in case.events) and waitid(child)

        case.at(2.1, finish)
        with ExitStack() as mocks:
            mocks.enter_context(self.read_at(field, 2, lambda: b''))
            if proc_only:
                mocks.enter_context(patch.object(case.host, 'child_exited', wait_after_signal))
            result = case.run()
        at = self.check_interrupted_sample(result, field)
        self.assertEqual(result['exit_observation'], 'proc_stat' if proc_only else 'waitid')
        self.assertEqual(result['returncode'], code)
        self.assertEqual(result['exit_host_ns'], at + 100_000_000)
        self.assertEqual(result['host_span_ns'], at - result['launch_host_ns'])
        self.assertEqual(case.log.read_bytes(), fixtures.REGISTERED + data + summary)
        self.assertEqual(result['guest_log']['sha256'], fixtures.sha(case.log))
        self.cleaned(result)
        return result

    def test_delayed_waitid_with_clean_output(self):
        self.assertTrue(self.run_terminal_empty('cmdline')['ok'])

    def test_owned_terminal_proc_state_with_clean_output(self):
        self.assertTrue(self.run_terminal_empty('maps', proc_only=True)['ok'])

    def test_terminal_empty_partial_csv(self):
        result = self.run_terminal_empty('maps', data=fixtures.CSV[:-4], summary=b'')
        self.assertFalse(result['ok'])
        self.assertIn('malformed, interrupted or extra stdout CSV rows', result['work_error'])

    def test_terminal_empty_bad_exit_with_completed_work(self):
        result = self.run_terminal_empty('cmdline', code=1)
        self.assertFalse(result['ok'])
        self.assertIn('exit status 1', result['error'])
        self.assertEqual(result['work']['units'], 3)

    def test_wait_does_not_relax_work_clock(self):
        data = fixtures.CSV.replace(b'1796256002000000000', b'1796256002040000000')
        result = self.run_terminal_empty('maps', data=data)
        self.assertFalse(result['ok'])
        self.assertIn('launch-through-exit bound', result['work_error'])

    def test_nonempty_argv_racing_exit_still_fails(self):
        self.reject_argv_at_exit(lambda _: b'\0')

    def test_trailing_empty_arg_racing_exit_still_fails(self):
        self.reject_argv_at_exit(lambda argv: argv + b'\0')

    def reject_argv_at_exit(self, alter):
        case = self.case
        case.at(.05, case.register)

        def wrong_argv():
            case.complete()
            return alter((case.proc / 'cmdline').read_bytes())

        with self.read_at('cmdline', 2, wrong_argv):
            result = case.run()
        self.assertFalse(result['ok'])
        self.assertNotIn('empty_proc_read', result)
        self.assertEqual(result['reason'], 'live_verification_failed')
        self.assertEqual(result['last_sample_error'], 'unexpected live worker argv')
        self.assertEqual(result['error'], result['last_sample_error'])
        self.assertEqual(result['returncode'], 0)
        self.assertEqual(result['work']['units'], 3)
        at = case.START + 2 * self.worker.NSEC
        self.assertEqual(case.events[1][2], at)
        self.assertLess(result['last_live_host_ns'], at)
        self.cleaned(result)

    def test_observation_respects_monotonic_watchdog(self):
        case = self.case
        case.at(.05, case.register)
        case.at(9.01, case.complete)
        with self.read_at('maps', 8.95, lambda: b''):
            result = case.run()
        self.check_interrupted_sample(result, 'maps', 8.95)
        self.assertEqual(result['reason'], 'watchdog')
        self.assertFalse(result['ok'])
        self.assertEqual(case.events[1][2] - case.START, 9 * self.worker.NSEC)

    def test_observation_respects_hard_wall_guard(self):
        case = self.case
        case.at(.05, case.register)
        case.at(2.05, lambda: setattr(case, 'wall_base', case.host.STOP_AT - self.worker.CLEANUP))
        with self.read_at('maps', 2, lambda: b''):
            result = case.run()
        self.check_interrupted_sample(result, 'maps')
        self.assertEqual(result['reason'], 'watchdog')
        self.assertEqual(case.events[1][2] - case.START, 2_050_000_000)
        self.assertFalse(result['ok'])

    def test_oversize_at_exit_fails_without_truncating_log(self):
        case = self.case
        diagnostic = b'x' * self.worker.LOG_LIMIT + b'\n'
        case.at(.05, case.register)
        case.at(2.1, lambda: case.complete(diagnostic=diagnostic))
        result = case.run()
        self.assertFalse(result['ok'])
        self.assertEqual(result['returncode'], 0)
        self.assertEqual(result['work_error'], 'oversized guest log')
        self.assertNotIn('guest_log', result)
        self.assertEqual(case.log.read_bytes(), fixtures.REGISTERED + fixtures.CSV
                         + fixtures.SUMMARY + diagnostic)

    def test_real_regular_eof_handles_more_than_pipe_capacity(self):
        worker = self.worker
        path = self.case.root / 'guest.log'
        program = ('import os, sys\n'
                   'sys.stdout.buffer.write(b"x" * int(sys.argv[1]))\n'
                   'sys.stdout.buffer.flush()\n'
                   'os.write(2, b"stderr\\n")\n')
        with worker.guest_log(path) as (writer, reader):
            captured = bytearray()
            worker.drain(reader, path, captured)
            self.assertEqual(captured, b'')
            rc = subprocess.run([sys.executable, '-c', program, str(worker.LOG_LIMIT - 7)],
                                stdout=writer, stderr=subprocess.STDOUT, timeout=5).returncode
            self.assertEqual(rc, 0)
            final = worker.archive_log(reader, path, captured)
            self.assertEqual(final, b'x' * (worker.LOG_LIMIT - 7) + b'stderr\n')
            self.assertEqual(final, path.read_bytes())


if __name__ == '__main__':
    unittest.main()

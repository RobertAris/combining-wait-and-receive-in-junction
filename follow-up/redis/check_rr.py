"""Offline checks for the generated Redis supervisor using synthetic Linux inputs."""

import contextlib
import io
import json
from pathlib import Path
import runpy
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


HERE = Path(__file__).resolve().parent
ORIGINAL = HERE / 'host_redis.py'
GENERATOR = runpy.run_path(str(HERE / 'make_rr.py'))
SOURCE = ORIGINAL.read_bytes()
DERIVED = GENERATOR['derive'](SOURCE)
PID = 4100
ARGS = ('fixture', '42000', '15', '4')


class Clock:
    def __init__(self, wall):
        self.ns = 0
        self.wall_base = int(wall * 1_000_000_000)
        self.on_sleep = None

    def monotonic_ns(self):
        return self.ns

    def monotonic(self):
        return self.ns / 1_000_000_000

    def time_ns(self):
        return self.wall_base + self.ns

    def time(self):
        return self.time_ns() / 1_000_000_000

    def sleep(self, seconds):
        self.ns += round(seconds * 1_000_000_000)
        if self.on_sleep:
            self.on_sleep()


class GeneratorTests(unittest.TestCase):
    def test_pin_and_anchors(self):
        derive = GENERATOR['derive']
        self.assertEqual(DERIVED, derive(SOURCE))
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            derive(SOURCE + b'\n')
        splice = GENERATOR['splice']
        for source, count in (('abc', 0), ('one one', 2)):
            with self.subTest(count=count), self.assertRaisesRegex(ValueError, f'found {count}'):
                splice(source, 'one', 'two')

    def test_cli_output_and_source_protection(self):
        with tempfile.TemporaryDirectory() as temp:
            original = Path(temp) / 'original.py'
            output = Path(temp) / 'host_redis_rr.py'
            original.write_bytes(SOURCE)

            def generate(destination):
                with patch.object(sys, 'argv', ['make_rr.py', str(original), str(destination)]):
                    GENERATOR['main']()

            generate(output)
            self.assertEqual(output.read_bytes(), DERIVED)
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                generate(original)
            self.assertEqual(original.read_bytes(), SOURCE)
            original.write_bytes(SOURCE + b'\n')
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                generate(output)
            self.assertEqual(output.read_bytes(), DERIVED)


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.rr = types.ModuleType('host_redis_rr')
        exec(compile(DERIVED, 'host_redis_rr.py', 'exec'), vars(self.rr))
        self.root = Path(self.enter(tempfile.TemporaryDirectory())).resolve()
        self.rr.PROC = self.root / 'proc'
        self.taskdir = self.rr.PROC / str(PID) / 'task'
        self.taskdir.mkdir(parents=True)
        self.clock = self.rr.time = Clock(self.rr.LAUNCH_BY - 600)
        self.masks = {0: {0}}
        # Supply Linux-only interfaces without touching host scheduling.
        os_values = dict(SCHED_OTHER=0, SCHED_RR=2, sched_getaffinity=self.masks.__getitem__,
                         sched_getscheduler=lambda pid: 0,
                         sched_getparam=lambda pid: types.SimpleNamespace(sched_priority=0))
        self.enter(patch.multiple(self.rr.os, create=True, **os_values))
        self.enter(patch.object(self.rr.resource, 'RLIMIT_RTPRIO', 14, create=True))
        self.enter(patch.object(self.rr.resource, 'getrlimit', return_value=(1, 1)))

    def enter(self, manager):
        entered = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        return entered

    def args(self, policy='other', threads=1):
        return self.rr.parse_args([*ARGS, '--threads', str(threads), '--foreground-policy', policy])

    def test_arguments(self):
        self.assertEqual(self.args().cpu, 4)
        self.assertEqual(self.args('rr', 4).foreground_policy, 'rr')
        invalid = [
            ARGS,
            (*ARGS, '--foreground-policy', 'fifo'),
            (*ARGS[:3], '5', '--foreground-policy', 'other'),
            (*ARGS, '--foreground-policy', 'other', '--threads', '2'),
            ('../escape', *ARGS[1:], '--foreground-policy', 'rr'),
            (ARGS[0], '48000', *ARGS[2:], '--foreground-policy', 'rr'),
            (*ARGS[:2], '14', ARGS[3], '--foreground-policy', 'rr'),
        ]
        for argv in invalid:
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    self.rr.parse_args(argv)
                self.assertEqual(error.exception.code, 2)

    def test_user(self):
        user = types.SimpleNamespace(pw_uid=1234)
        lookup = self.enter(patch.object(self.rr.pwd, 'getpwnam', return_value=user))
        with patch.multiple(self.rr.os, getuid=lambda: 1234, geteuid=lambda: 1234):
            self.rr.check_user()
        lookup.assert_called_once_with('jahnke')
        for real, effective in ((0, 1234), (1234, 0), (1235, 1235)):
            with self.subTest(real=real, effective=effective), patch.multiple(
                    self.rr.os, getuid=lambda: real, geteuid=lambda: effective):
                with self.assertRaisesRegex(self.rr.EpochError, 'jahnke'):
                    self.rr.check_user()

    def throttle(self, runtime='950000', period='1000000'):
        kernel = self.rr.PROC / 'sys/kernel'
        kernel.mkdir(parents=True, exist_ok=True)
        (kernel / 'sched_rt_runtime_us').write_text(runtime + '\n')
        (kernel / 'sched_rt_period_us').write_text(period + '\n')

    def test_host_preflight(self):
        self.throttle()
        boot = self.rr.PROC / 'sys/kernel/random/boot_id'
        boot.parent.mkdir()
        boot.write_text(self.rr.BOOT + '\n')
        self.rr.SYS_MODULE = self.root / 'modules'
        self.rr.SYS_MODULE.mkdir()
        self.enter(patch.object(self.rr.platform, 'uname', return_value=types.SimpleNamespace(
            system='Linux', machine='x86_64', release='fixture', node='amd114')))
        self.enter(patch.object(self.rr, 'capture', return_value='[]'))
        self.enter(patch.object(self.rr, 'check_data_ip', return_value={'fixture': True}))
        evidence = {}
        self.rr.check_host(4, 15, evidence)
        self.assertEqual(evidence['allowed_cpus'], [0])
        self.assertEqual(evidence['supervisor_scheduling']['rtprio_limit'], [1, 1])
        self.assertEqual(evidence['rt_throttle'], {'runtime_us': 950000, 'period_us': 1000000})
        for limit in ((0, 1), (1, 2), (1, -1), (-1, -1)):
            with self.subTest(limit=limit), patch.object(self.rr.resource, 'getrlimit', return_value=limit):
                with self.assertRaisesRegex(self.rr.EpochError, 'RLIMIT_RTPRIO'):
                    self.rr.check_host(4, 15, {})
        for policy, priority in ((2, 0), (0, 1)):
            with self.subTest(policy=policy, priority=priority), patch.multiple(
                    self.rr.os, sched_getscheduler=lambda pid: policy,
                    sched_getparam=lambda pid: types.SimpleNamespace(sched_priority=priority)):
                with self.assertRaisesRegex(self.rr.EpochError, 'OTHER/0'):
                    self.rr.check_host(4, 15, {})
        self.masks[0] = {0, 4}
        with self.assertRaisesRegex(self.rr.EpochError, 'pinned to CPU 0'):
            self.rr.check_host(4, 15, {})
        self.masks[0] = {0}
        for runtime, period in (('-1', '100'), ('0', '100'), ('100', '100'), ('101', '100'), ('1', '0')):
            with self.subTest(runtime=runtime, period=period):
                self.throttle(runtime, period)
                with self.assertRaisesRegex(self.rr.EpochError, 'RT throttle'):
                    self.rr.check_host(4, 15, {})
        self.throttle('broken')
        with self.assertRaises(ValueError):
            self.rr.check_host(4, 15, {})
        self.throttle()
        (self.rr.PROC / 'sys/kernel/sched_rt_period_us').unlink()
        with self.assertRaises(FileNotFoundError):
            self.rr.check_host(4, 15, {})

    def task(self, tid, *, ticks=None, policy=0, priority=0, mask=(4,)):
        folder = self.taskdir / str(tid)
        folder.mkdir(exist_ok=True)
        fields = ['0'] * 39
        fields[0] = 'S'
        fields[19] = str(tid + 1000 if ticks is None else ticks)
        fields[37] = str(priority)
        fields[38] = str(policy)
        (folder / 'stat').write_text(f'{tid} (some ) task) {" ".join(fields)}\n')
        self.masks[tid] = set(mask)

    def remove_task(self, tid):
        folder = self.taskdir / str(tid)
        (folder / 'stat').unlink()
        folder.rmdir()

    def fixture(self, policy='other', io_threads=1):
        tids = range(PID, PID + io_threads + 4)
        for tid in tids:
            self.task(tid, policy=2 if policy == 'rr' else 0, priority=int(policy == 'rr'))
        return dict(settings=dict(io_threads=io_threads, foreground_policy=policy),
                    process=dict(start_ticks=PID + 1000, thread_affinity={str(tid): [4] for tid in tids}),
                    scheduling=dict(samples=[], first_ns=None, last_ns=None, max_gap_ns=0, qualified=False))

    def assert_sample_fails(self, state, message, error=None):
        with self.assertRaisesRegex(error or self.rr.EpochError, message):
            self.rr.sample_scheduling(PID, state)
        scheduling = state['scheduling']
        self.assertFalse(scheduling['qualified'])
        self.assertRegex(scheduling['samples'][-1]['error'], message)

    def test_initial_inventory(self):
        state = self.fixture()
        self.remove_task(PID + 1)
        self.assert_sample_fails(state, 'expected leader and 5 Redis tasks')
        state = self.fixture('rr', 4)
        self.task(PID + 8, policy=2, priority=1)
        self.assert_sample_fails(state, 'expected leader and 8 Redis tasks')

    def test_readiness_identity(self):
        state = self.fixture()
        self.task(PID, ticks=7000)
        self.assert_sample_fails(state, 'leader start ticks changed')
        state = self.fixture()
        self.remove_task(PID + 1)
        self.task(PID + 9)
        self.assert_sample_fails(state, 'thread set changed during readiness')

    def test_later_drift(self):
        for change, message in ((dict(ticks=9000), 'start ticks changed'),
                                (dict(policy=2), 'policy/priority differs'),
                                (dict(priority=1), 'policy/priority differs'),
                                (dict(mask=(3, 4)), 'affinity differs')):
            with self.subTest(change=change):
                state = self.fixture()
                self.rr.sample_scheduling(PID, state)
                self.clock.ns += 500_000_000
                self.task(PID + 1, **change)
                self.assert_sample_fails(state, message)
                self.assertEqual(state['scheduling']['max_gap_ns'], 500_000_000)
        state = self.fixture()
        self.rr.sample_scheduling(PID, state)
        self.remove_task(PID + 1)
        self.task(PID + 9)
        self.assert_sample_fails(state, 'thread set changed since readiness')

    def test_incomplete_sample(self):
        state = self.fixture()
        (self.taskdir / str(PID + 1) / 'stat').unlink()
        self.assert_sample_fails(state, 'No such file', FileNotFoundError)
        self.assertIn(str(PID), state['scheduling']['samples'][0]['threads'])

    def test_inventory_changes_during_sample(self):
        state = self.fixture()

        def affinity(tid):
            if tid == PID:
                self.task(PID + 9)
            return self.masks[tid]

        with patch.object(self.rr.os, 'sched_getaffinity', side_effect=affinity):
            self.assert_sample_fails(state, 'thread set changed during scheduling sample')

    def test_excessive_sample_gap(self):
        state = self.fixture('rr', 4)
        self.rr.sample_scheduling(PID, state)
        self.assertTrue(state['scheduling']['qualified'])
        self.clock.ns += 1_000_000_001
        self.assert_sample_fails(state, 'sample gap exceeded one second')
        self.assertEqual(state['scheduling']['max_gap_ns'], 1_000_000_001)

    def test_gap_includes_time_spent_reading_threads(self):
        state = self.fixture()

        def slow_affinity(tid):
            if tid == PID:
                self.clock.ns += 400_000_000
            return self.masks[tid]

        with patch.object(self.rr.os, 'sched_getaffinity', side_effect=slow_affinity):
            self.rr.sample_scheduling(PID, state)
            self.clock.ns += 500_000_000
            self.assert_sample_fails(state, 'sample gap exceeded one second')

    def simulated_epoch(self, policy, threads, stop_ns, *, drift=False, returncode=0, loader_path='/libs'):
        self.fixture(policy, threads)
        args = self.args(policy, threads)
        elf = self.root / 'redis-bin/usr/bin/redis-server'
        elf.parent.mkdir(parents=True)
        elf.touch()
        folder = self.root / 'redis-epochs' / args.epoch
        ready = []

        def stop_when_due():
            if self.clock.ns >= stop_ns:
                ready.append(json.loads((folder / 'state.json').read_text()))
                if drift:
                    self.masks[PID + 1] = {5}
                (folder / 'stop').touch()

        def start_child(argv, **kwargs):
            kwargs['stdout'].write(b'* Ready to accept connections tcp\n')
            return types.SimpleNamespace(pid=PID)

        def verify(pid, elf, elf_info, argv, settings, hashes, dependencies, evidence):
            evidence.update(argv=argv, start_ticks=PID + 1000,
                            thread_affinity={task.name: [4] for task in self.taskdir.iterdir()})

        def cleanup(child, evidence):
            evidence.update(term_timed_out=False, fixture=True)
            return returncode

        self.clock.on_sleep = stop_when_due
        with patch.multiple(
                self.rr, check_host=lambda *args: None, manifest=lambda *args: {elf: 'hash'},
                library_dirs=lambda tree: loader_path,
                verified_file=lambda *args, **kwargs: contextlib.nullcontext((9, elf.stat())),
                check_software=lambda *args: {}, verify_process=verify, exited=lambda child: False,
                cleanup=cleanup), patch.object(self.rr.subprocess, 'Popen', side_effect=start_child) as launch:
            with contextlib.redirect_stderr(io.StringIO()):
                status = self.rr.run_epoch(self.root, args, [])
        argv, = launch.call_args.args
        self.assertTrue(launch.call_args.kwargs['start_new_session'])
        self.assertEqual(launch.call_args.kwargs['pass_fds'], (9,))
        return status, argv, ready[0], json.loads((folder / 'receipt.json').read_text())

    def assert_clean_epoch(self, policy, threads, loader_path):
        status, argv, ready, receipt = self.simulated_epoch(policy, threads, 1_200_000_000,
                                                            loader_path=loader_path)
        self.assertEqual(status, 0)
        self.assertEqual(ready['phase'], 'ready')
        self.assertEqual(receipt['phase'], 'finished')
        self.assertEqual(receipt['reason'], 'requested')
        self.assertEqual(receipt['settings']['foreground_policy'], policy)
        expected_prefix = ['/usr/bin/taskset', '-c', '4', '/usr/bin/chrt']
        expected_prefix += ['-r', '1'] if policy == 'rr' else ['-o', '0']
        if loader_path:
            expected_prefix += ['/usr/bin/env', f'LD_LIBRARY_PATH={loader_path}']
        expected_redis_argv = ['/proc/self/fd/9', *receipt['settings']['options']]
        self.assertEqual(argv, expected_prefix + expected_redis_argv)
        self.assertEqual(ready['argv'], argv)
        self.assertEqual(ready['settings'], receipt['settings'])
        self.assertTrue(ready['scheduling']['qualified'])
        folder = self.root / 'redis-epochs' / ARGS[0]
        process = json.loads((folder / 'process.json').read_text())
        self.assertEqual(process['argv'], expected_redis_argv)
        self.assertEqual(process['settings'], ready['settings'])
        schedule = receipt['scheduling']
        self.assertTrue(schedule['qualified'])
        samples = schedule['samples']
        self.assertEqual(process['scheduling']['samples'], samples[:1])
        self.assertGreaterEqual(len(samples), 4)
        self.assertEqual(schedule['first_ns'], samples[0]['monotonic_ns'])
        self.assertEqual(schedule['last_ns'], 1_200_000_000)
        self.assertEqual(schedule['max_gap_ns'], 500_000_000)
        expected_leader = dict(start_ticks=PID + 1000, affinity=[4],
                               policy=2 if policy == 'rr' else 0, priority=int(policy == 'rr'))
        for sample in samples:
            self.assertEqual(sample['threads'][str(PID)], expected_leader)
            self.assertEqual(len(sample['threads']), threads + 4)

    def test_other_inherits_from_argv(self):
        self.assert_clean_epoch('other', 1, '')

    def test_rr_inherits_from_argv(self):
        self.assert_clean_epoch('rr', 4, '/libs')

    def test_stop_rechecks_before_periodic_sample_is_due(self):
        status, _, ready, receipt = self.simulated_epoch('rr', 1, 100_000_000, drift=True)
        self.assertEqual(status, 1)
        self.assertTrue(ready['scheduling']['qualified'])
        self.assertTrue(receipt['cleanup']['fixture'])
        self.assertEqual(receipt['reason'], 'error')
        self.assertFalse(receipt['scheduling']['qualified'])
        failed = receipt['scheduling']['samples'][-1]
        self.assertEqual(failed['monotonic_ns'], 100_000_000)
        self.assertEqual(failed['threads'][str(PID + 1)]['affinity'], [5])
        self.assertIn('affinity differs', failed['error'])

    def test_cleanup_error_removes_qualification(self):
        status, _, _, receipt = self.simulated_epoch('other', 1, 100_000_000, returncode=1)
        self.assertEqual(status, 1)
        self.assertFalse(receipt['scheduling']['qualified'])
        self.assertIn('Redis exited 1', receipt['errors'])


if __name__ == '__main__':
    unittest.main()

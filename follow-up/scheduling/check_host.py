"""Exercise the generated supervisor against offline procfs and process fixtures."""

import contextlib
import hashlib
import io
import json
import os
import runpy
import signal
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock


HERE = Path(__file__).resolve().parent
SOURCE = HERE.parent / 'burst' / 'host_service.py'
GENERATOR = runpy.run_path(str(HERE / 'make_host.py'))
PIN = 'b6f10224b4ed07795e8b077e7c009f1b46aaef3c3c9b7315b0e5759bb8c2fdc2'
SETTINGS = dict(sched_rr_timeslice_ms=100, sched_rt_period_us=1000000,
                sched_rt_runtime_us=950000)
TOKEN = 'a' * 32
UID, GID, PID = 1101, 1102, 1234


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding='utf-8')


def stat_line(tid, started):
    # Deliberately include whitespace and a closing paren in comm.
    return f'{tid} (mc) worker) S ' + '0 ' * 18 + f'{started} 0 0\n'


def map_row(path, span):
    stat = path.stat()
    device = f'{os.major(stat.st_dev):x}:{os.minor(stat.st_dev):x}'
    return f'{span} r-xp 00000000 {device} {stat.st_ino} {path}\n'


class Fixture:
    def __init__(self, directory, generated, policy='rr', workers=1, stop_at=1.6):
        self.directory = directory
        self.host = ModuleType('fixture_host')
        exec(compile(generated, 'fixture_host.py', 'exec'), vars(self.host))
        host = self.host
        host.ROOT = directory / 'server'
        host.PROC = directory / 'proc'
        host.MODULES = directory / 'modules'
        host.MODULES.mkdir()
        self.kernel = host.PROC / 'sys/kernel'
        write(self.kernel / 'random/boot_id', host.BOOT + '\n')
        for name, value in SETTINGS.items():
            write(self.kernel / name, f'{value}\n')

        self.base = host.ROOT / 'followup'
        self.folder = self.base / 'services' / 'test-service'
        self.elf = self.base / host.MEMCACHED
        self.lib = self.base / 'deps/usr/lib/x86_64-linux-gnu/libevent.so'
        write(self.elf, 'staged Memcached')
        write(self.lib, 'staged libevent')
        self.software = {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                         for path in (self.elf, self.lib)}
        write(self.base / 'software.json', json.dumps(self.software))
        self.proc = host.PROC / str(PID)
        write(self.proc / 'maps', map_row(self.elf, '1000-2000') + map_row(self.lib, '3000-4000'))
        (self.proc / 'exe').symlink_to(self.elf)
        (self.proc / 'map_files').mkdir()
        (self.proc / 'map_files/1000-2000').symlink_to(self.elf)
        (self.proc / 'map_files/3000-4000').symlink_to(self.lib)
        write(self.proc / 'stat', stat_line(PID, 100))
        write(self.proc / 'sched', 'process scheduling counters\n')
        self.tids = list(range(PID, PID + workers + 2))
        for tid in self.tids:
            task = self.proc / 'task' / str(tid)
            write(task / 'comm', 'memcached worker\n')
            write(task / 'stat', stat_line(tid, tid))
            write(task / 'schedstat', '1 2 3\n')
            write(task / 'status', f'Uid:\t{UID}\t{UID}\t{UID}\t{UID}\n'
                                   f'Gid:\t{GID}\t{GID}\t{GID}\t{GID}\n')

        self.policy = policy
        self.workers = workers
        cpus = {4} if workers == 1 else {4, 5, 6, 7}
        self.cpus = {tid: set(cpus) for tid in self.tids}
        self.cpus[0] = {0, 4}
        self.policies = {tid: 2 if policy == 'rr' else 0 for tid in self.tids}
        self.priorities = {tid: 1 if policy == 'rr' else 0 for tid in self.tids}
        self.policies[0] = self.priorities[0] = 0
        self.stop_at = stop_at
        self.now = 0
        self.wall_start = host.LAUNCH_AT - 600
        self.events = []
        self.exited = False
        self.child = mock.Mock(pid=PID, returncode=None)
        self.child.wait.side_effect = self.reap
        self.on_sleep = mock.Mock()
        host.time = SimpleNamespace(monotonic=lambda: self.now,
                                    monotonic_ns=lambda: round(self.now * 1e9),
                                    time=lambda: self.wall_start + self.now,
                                    time_ns=lambda: round(host.time.time() * 1e9),
                                    sleep=self.sleep)
        host.sys = SimpleNamespace(platform='linux')
        host.signal = SimpleNamespace(SIGTERM=signal.SIGTERM, SIGKILL=signal.SIGKILL,
                                      SIGHUP=signal.SIGHUP, SIGINT=signal.SIGINT,
                                      signal=mock.Mock())
        host.pwd = SimpleNamespace(getpwnam=mock.Mock(return_value=SimpleNamespace(pw_uid=UID, pw_gid=GID)))
        host.os = SimpleNamespace(SCHED_OTHER=0, SCHED_RR=2, P_PID=1, WEXITED=4,
                                  WNOHANG=1, WNOWAIT=0x01000000, environ={'PATH': '/usr/bin:/bin'},
                                  O_RDONLY=os.O_RDONLY, O_NONBLOCK=os.O_NONBLOCK,
                                  open=self.read_only_open, close=os.close, fdopen=os.fdopen,
                                  fstat=os.fstat, major=os.major, minor=os.minor, readlink=os.readlink)
        host.os.geteuid = mock.Mock(return_value=0)
        host.os.sched_getscheduler = mock.Mock(side_effect=self.policies.__getitem__)
        host.os.sched_getparam = mock.Mock(side_effect=lambda n: SimpleNamespace(sched_priority=self.priorities[n]))
        host.os.sched_getaffinity = mock.Mock(side_effect=self.cpus.__getitem__)
        host.os.sched_setaffinity = mock.Mock(side_effect=self.set_supervisor_affinity)
        host.os.sched_setscheduler = mock.Mock(side_effect=AssertionError('scheduler write'))
        host.os.waitid = mock.Mock(side_effect=self.waitid)
        host.os.killpg = mock.Mock(side_effect=self.killpg)
        host.subprocess = SimpleNamespace(Popen=mock.Mock(return_value=self.child), STDOUT=-2)
        host.machine = mock.Mock(return_value={'machine': 'offline fixture'})
        host.output = mock.Mock(return_value=dict(exit=0, output=json.dumps([
            dict(ifname=host.NIC, addr_info=[dict(family='inet', local=host.IP)])])))

    def read_only_open(self, path, flags):
        if flags != os.O_RDONLY | os.O_NONBLOCK or not Path(path).resolve().is_relative_to(self.directory):
            raise AssertionError(f'unexpected fixture open: {path}, {flags}')
        return os.open(path, flags)

    def set_supervisor_affinity(self, tid, cpus):
        if tid != 0 or cpus != {0}:
            raise AssertionError(f'unexpected supervisor affinity write: {tid}, {cpus}')
        self.cpus[tid] = set(cpus)

    def waitid(self, kind, pid, flags):
        if (kind, pid, flags) != (1, PID, 0x01000005):
            raise AssertionError('service leader must remain unreaped through group cleanup')
        return object() if self.exited else None

    def killpg(self, pid, sig):
        self.events.append(('killpg', pid, sig))
        self.exited = True

    def reap(self, timeout):
        self.events.append(('wait', timeout))
        self.child.returncode = -signal.SIGTERM
        return self.child.returncode

    def sleep(self, delay):
        self.now += delay
        self.on_sleep()
        if self.stop_at is not None and self.now >= self.stop_at and not (self.folder / 'STOP').exists():
            write(self.folder / 'STOP', '')

    def run(self, *, stack='linux', seconds=2, options=None):
        argv = [stack, 'test-service', '42017', str(seconds), '--threads', str(self.workers),
                '--launch-token', TOKEN, '--control-port', '42']
        if options is None:
            options = ['--foreground-policy', self.policy]
        with mock.patch.object(sys, 'argv', ['host_policy.py', *argv, *options]):
            self.host.main()

    def receipt(self, name):
        return json.loads((self.folder / f'{name}.json').read_text())

    def samples(self):
        return [json.loads(line) for line in (self.folder / 'task-samples.jsonl').read_text().splitlines()]


class HostChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.generated = GENERATOR['derive'](SOURCE.read_bytes())

    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.directory = Path(directory).resolve()

    def fixture(self, **kwargs):
        directory = Path(tempfile.mkdtemp(dir=self.directory))
        return Fixture(directory, self.generated, **kwargs)

    def test_generator_cli_and_exclusive_destination(self):
        destination = self.directory / 'host_policy.py'
        GENERATOR['main']([str(SOURCE), str(destination)])
        self.assertEqual(destination.read_bytes(), self.generated)
        stale = self.directory / 'stale.py'
        stale.write_bytes(SOURCE.read_bytes() + b'\n')
        refused = self.directory / 'refused.py'
        dangling = self.directory / 'dangling.py'
        dangling.symlink_to(refused)
        for source, target, error in ((stale, refused, 'stale supervisor source'),
                                      (SOURCE, destination, 'File exists'),
                                      (SOURCE, dangling, 'File exists')):
            with self.subTest(source=source, target=target):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
                    GENERATOR['main']([str(source), str(target)])
                self.assertEqual(raised.exception.code, 2)
                self.assertIn(error, stderr.getvalue())
        self.assertFalse(refused.exists())
        self.assertTrue(dangling.is_symlink())
        self.assertEqual(destination.read_bytes(), self.generated)
        self.assertEqual(hashlib.sha256(SOURCE.read_bytes()).hexdigest(), PIN)

    def test_both_policies_issue_exact_exec_chain_and_receipts(self):
        for policy, workers, cpu_arg, flag, priority in (('other', 1, '4', '-o', 0),
                                                         ('rr', 4, '4,5,6,7', '-r', 1)):
            with self.subTest(policy=policy):
                f = self.fixture(policy=policy, workers=workers)
                f.run()
                call = f.host.subprocess.Popen.call_args
                self.assertEqual(call.args, (['taskset', '-c', cpu_arg, 'chrt', flag, str(priority),
                                             'setpriv', '--reuid', str(UID), '--regid', str(GID),
                                             '--init-groups', '--no-new-privs', 'env',
                                             f'LD_LIBRARY_PATH={f.lib.parent}', str(f.elf), '-l', '10.10.1.1',
                                             '-p', '42017', '-U', '0', '-t', str(workers), '-m', '64',
                                             '-c', '256', '-B', 'ascii'],))
                self.assertTrue(call.kwargs['start_new_session'])
                self.assertEqual(call.kwargs['env'], {'PATH': '/usr/bin:/bin'})
                self.assertEqual(f.events, [('killpg', PID, signal.SIGTERM),
                                            ('killpg', PID, signal.SIGKILL), ('wait', 2)])
                f.host.pwd.getpwnam.assert_called_once_with('jahnke')
                f.host.os.sched_setaffinity.assert_called_once_with(0, {0})
                f.host.os.sched_setscheduler.assert_not_called()
                for name, value in SETTINGS.items():
                    self.assertEqual((f.kernel / name).read_text(), f'{value}\n')
                launch = f.receipt('launch')
                ready = f.receipt('verified-server')
                for record in (launch, ready):
                    self.assertEqual(record['argv'], call.args[0])
                    self.assertEqual(record['launch_token'], TOKEN)
                    self.assertEqual(record['source_sha256'], PIN)
                    self.assertEqual(record['phase']['boot'], f.host.BOOT)
                    self.assertEqual(record['foreground_policy'], policy)
                    self.assertEqual(record['kernel_scheduler'], SETTINGS)
                    self.assertEqual(record['supervisor_scheduling'], dict(policy=0, priority=0, cpus=[0]))
                    self.assertEqual(record['target_scheduling'], dict(policy=2 if policy == 'rr' else 0,
                                     priority=priority, cpus=sorted(f.cpus[PID])))
                    self.assertEqual(record['server_elf_sha256'], f.software[str(f.elf)])
                self.assertEqual(ready['exe']['path'], str(f.elf))
                self.assertEqual(ready['mapped']['memcached']['inode'], ready['exe']['inode'])
                self.assertEqual(ready['mapped']['libevent']['sha256'], f.software[str(f.lib)])
                self.assertEqual(ready['primed_thread_set'], [[tid, tid] for tid in f.tids])
                samples = f.samples()
                priming = [sample for sample in samples if sample['stage'] == 'priming']
                self.assertEqual(ready['priming_monotonic_ns'], [s['monotonic_ns'] for s in priming[-2:]])
                self.assertLess(*ready['priming_monotonic_ns'])
                self.assertIn('running', {s['stage'] for s in samples})
                self.assertEqual(samples[-1]['stage'], 'stop')
                for sample in samples:
                    self.assertEqual(sample['errors'], [])
                    self.assertEqual(sample['thread_set'], ready['primed_thread_set'])
                    for entry in sample['threads'].values():
                        self.assertEqual({k: entry[k] for k in ready['target_scheduling']},
                                         ready['target_scheduling'])
                self.assertEqual(f.receipt('stop')['reason'], 'requested')
                self.assertFalse(f.receipt('stop')['scheduling_degraded'])

    def test_cli_rejects_unsupported_policy_stack_cpu_platform_and_boot(self):
        cases = (({}, {'options': []}, '--foreground-policy'),
                 ({}, {'options': ['--foreground-policy', 'fifo']}, 'invalid choice'),
                 ({}, {'stack': 'junction'}, 'invalid choice'),
                 ({}, {'options': ['--foreground-policy', 'rr', '--cpu', '5']}, 'CPU'),
                 ({'platform': 'darwin'}, {}, 'requires Linux'),
                 ({'boot': 'wrong'}, {}, 'wrong server boot'))
        for variant, argv, error in cases:
            with self.subTest(error=error, argv=argv):
                f = self.fixture()
                if 'platform' in variant:
                    f.host.sys.platform = variant['platform']
                if 'boot' in variant:
                    write(f.kernel / 'random/boot_id', variant['boot'])
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
                    f.run(**argv)
                self.assertEqual(raised.exception.code, 2)
                self.assertIn(error, stderr.getvalue())
                f.host.subprocess.Popen.assert_not_called()
                f.host.os.sched_setaffinity.assert_not_called()

    def test_rr_requires_bounded_rt_budget_before_spawn(self):
        for value in (None, 'bad', '-1', '0', '1000000', '1000001'):
            with self.subTest(runtime=value):
                f = self.fixture()
                runtime = f.kernel / 'sched_rt_runtime_us'
                if value is None:
                    runtime.unlink()
                else:
                    write(runtime, value)
                with self.assertRaisesRegex(ValueError, 'RT bandwidth|sched_rt_runtime_us'):
                    f.run()
                f.host.subprocess.Popen.assert_not_called()
                self.assertFalse((f.folder / 'verified-server.json').exists())
                if value is None:
                    self.assertFalse(runtime.exists())
                else:
                    self.assertEqual(runtime.read_text(), value)
        f = self.fixture(policy='other', stop_at=.5)
        write(f.kernel / 'sched_rt_runtime_us', '-1')
        f.run(seconds=1)
        self.assertEqual(f.receipt('verified-server')['kernel_scheduler']['sched_rt_runtime_us'], -1)

    def test_preserves_phase_file_and_live_mapping_guards(self):
        f = self.fixture()
        f.host.output.return_value = dict(exit=0, output='[{"ifname": "wrong"}]')
        with self.assertRaisesRegex(ValueError, 'wrong Linux phase'):
            f.run()
        f.host.output.assert_called_once_with(['ip', '-j', '-4', 'address', 'show'])
        f.host.subprocess.Popen.assert_not_called()

        f = self.fixture()
        write(f.elf, 'modified staged file')
        with self.assertRaisesRegex(ValueError, 'staged software drift'):
            f.run()
        f.host.subprocess.Popen.assert_not_called()

        f = self.fixture(stop_at=None)
        write(f.proc / 'maps', map_row(f.elf, '1000-2000'))
        with self.assertRaises(SystemExit):
            f.run(seconds=1)
        self.assertFalse((f.folder / 'verified-server.json').exists())
        self.assertIn('libevent', f.samples()[-1]['mapping_error'])

    def test_policy_priority_affinity_and_credentials_gate_every_thread(self):
        for defect in ('policy', 'priority', 'affinity', 'credentials'):
            with self.subTest(defect=defect):
                f = self.fixture(stop_at=None)
                tid = f.tids[-1]
                if defect == 'policy':
                    f.policies[tid] = 0
                elif defect == 'priority':
                    f.priorities[tid] = 2
                elif defect == 'affinity':
                    f.cpus[tid].add(5)
                else:
                    write(f.proc / 'task' / str(tid) / 'status', 'Uid:\t0\t0\t0\t0\n')
                with self.assertRaises(SystemExit) as raised:
                    f.run(seconds=1)
                self.assertEqual(raised.exception.code, 1)
                self.assertFalse((f.folder / 'verified-server.json').exists())
                self.assertFalse(f.receipt('stop')['verified'])
                self.assertIn(f'TID {tid}', f.samples()[-1]['errors'][0])

    def test_thread_replacement_requires_two_new_matching_priming_samples(self):
        f = self.fixture(stop_at=.6)
        tid = f.tids[-1]
        replacement = tid + 100
        f.on_sleep.side_effect = lambda: write(f.proc / 'task' / str(tid) / 'stat', stat_line(tid, replacement))
        f.run(seconds=1)
        timestamps = f.receipt('verified-server')['priming_monotonic_ns']
        self.assertGreater(timestamps[0], f.samples()[0]['monotonic_ns'])
        self.assertEqual(f.receipt('verified-server')['primed_thread_set'][-1], [tid, replacement])

    def test_retains_degraded_samples_and_requested_cleanup(self):
        f = self.fixture(stop_at=2.8)
        tid = f.tids[-1]

        def change_thread():
            if .6 <= f.now < 1.5:
                f.cpus[tid] = {5}
                write(f.proc / 'task' / str(tid) / 'stat', stat_line(tid, tid + 100))
            else:
                f.cpus[tid] = {4}

        f.on_sleep.side_effect = change_thread
        f.run(seconds=4)
        running = [s for s in f.samples() if s['stage'] == 'running']
        self.assertIn(f'TID {tid} scheduling or affinity differs from target', running[0]['errors'])
        for sample in running:
            self.assertIn('service thread set differs from admission', sample['errors'])
        self.assertEqual(f.samples()[-1]['threads'][str(tid)]['cpus'], [4])
        ready = f.receipt('verified-server')
        self.assertEqual(ready['primed_thread_set'][-1], [tid, tid])
        stop = f.receipt('stop')
        self.assertEqual(stop['reason'], 'requested')
        self.assertTrue(stop['scheduling_degraded'])
        self.assertEqual(stop['degraded_samples'], len(running) + 1)

    def test_watchdog_wins_when_stop_appears_on_deadline_poll(self):
        seconds = 1
        f = self.fixture(stop_at=seconds)
        with self.assertRaises(SystemExit) as raised:
            f.run(seconds=seconds)
        self.assertEqual(raised.exception.code, 1)
        self.assertTrue((f.folder / 'STOP').exists())
        stop = f.receipt('stop')
        self.assertTrue(stop['verified'])
        self.assertEqual(stop['reason'], 'watchdog')
        for sample in f.samples():
            self.assertLess(sample['monotonic_ns'], seconds * 1_000_000_000)
        self.assertEqual(f.events, [('killpg', PID, signal.SIGTERM),
                                    ('killpg', PID, signal.SIGKILL), ('wait', 2)])

    def test_watchdog_wins_when_stop_sample_crosses_cutoff(self):
        for cutoff, seconds in (('duration', 1), ('wall', 2)):
            with self.subTest(cutoff=cutoff):
                f = self.fixture(stop_at=.85)
                if cutoff == 'wall':
                    def spawn_after_wall_clock_jump(*args, **kwargs):
                        # Move wall time after the last launch-window check.
                        f.wall_start = f.host.STOP_AT - 6
                        return f.child

                    f.host.subprocess.Popen.side_effect = spawn_after_wall_clock_jump

                process_sample = f.host.process_sample

                def sample_across_cutoff(*args):
                    data = process_sample(*args)
                    if (f.folder / 'STOP').exists():
                        f.now += .2
                    return data

                f.host.process_sample = sample_across_cutoff
                with self.assertRaises(SystemExit) as raised:
                    f.run(seconds=seconds)
                self.assertEqual(raised.exception.code, 1)
                stop = f.receipt('stop')
                self.assertTrue(stop['verified'])
                self.assertEqual(stop['reason'], 'watchdog')
                final_sample = f.samples()[-1]
                self.assertEqual(final_sample['stage'], 'stop')
                self.assertLess(final_sample['monotonic_ns'], 1_000_000_000)
                self.assertEqual(f.events, [('killpg', PID, signal.SIGTERM),
                                            ('killpg', PID, signal.SIGKILL), ('wait', 2)])

    def test_retains_partial_thread_sample_and_recovers(self):
        f = self.fixture(stop_at=2.8)
        tid = f.tids[-1]

        def get_scheduler(n):
            if n == tid and .6 <= f.now < 1.5:
                raise ProcessLookupError('thread disappeared')
            return f.policies[n]

        f.host.os.sched_getscheduler.side_effect = get_scheduler
        f.run(seconds=4)
        running = [s for s in f.samples() if s['stage'] == 'running']
        self.assertIn('thread disappeared', running[0]['threads'][str(tid)]['error'])
        self.assertEqual(running[1]['errors'], [])
        self.assertEqual(f.receipt('stop')['degraded_samples'], 1)

    def test_rr_retains_failed_sample_and_stops_if_rt_guard_breaks(self):
        f = self.fixture(stop_at=None)
        read = f.host.read
        runtime = f.kernel / 'sched_rt_runtime_us'

        def read_with_drift(path):
            if path == runtime and f.now >= .6:
                return '-1'
            return read(path)

        f.host.read = read_with_drift
        with self.assertRaises(SystemExit) as raised:
            f.run(seconds=3)
        self.assertEqual(raised.exception.code, 1)
        stop = f.receipt('stop')
        self.assertEqual(stop['reason'], 'rt_guard')
        self.assertTrue(stop['verified'])
        self.assertTrue(stop['scheduling_degraded'])
        self.assertEqual(f.samples()[-1]['kernel_scheduler']['sched_rt_runtime_us'], -1)
        self.assertEqual(runtime.read_text(), '950000\n')


if __name__ == '__main__':
    unittest.main()

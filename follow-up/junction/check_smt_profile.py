"""Exercise the generated supervisors offline with the archived stock inputs."""

import ast
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from smt_profile import render


INPUTS = (Path(__file__).resolve().parents[2] / 'artifacts/extension-2026-12-02'
          / 'burst/junction-focus')
NAMES = ('start_hw.py', 'host_hw50.py', 'guest_file_hw_1.py')
OUTPUTS = ('start_smt.py', 'host_smt.py', 'guest_file_smt_1.py')
PLACEMENT = dict(root='/users/jahnke/junction-dec02-stretch-329924/server',
                 boot='55c9e9ad-ad82-4822-b0e4-807c6e312591', cpus=[2, 3, 4],
                 bdf='0000:41:00.0', logical_interface='enp65s0f0np0', ipv4='10.10.1.1',
                 prefixlen=24, lower_interface='enp65s0f0np0', management_iface='not-data')
ARGS = ['ias', 'nobw', 'noht', 'noidlefastwake', 'numanode', '-1', '2,3,4,18',
        'nicpci', '0000:41:00.0']
COUNTER = 'se.nr_migrations : 4'
COUNTER_FAILURES = (
    ('unreadable opening counter', 0, None, 'No such file'),
    ('missing opening counter', 0, 'nr_switches : 8', 'missing or malformed guest migration counter'),
    ('malformed opening counter', 0, 'se.nr_migrations : bad', 'missing or malformed guest migration counter'),
    ('missing closing counter', 1, 'nr_switches : 8', 'missing or malformed guest migration counter'),
    ('malformed closing counter', 1, 'se.nr_migrations : bad', 'missing or malformed guest migration counter'),
    ('round trip at first CPU observation', 1, 'se.nr_migrations : 6', 'migrated inside sample'),
    ('round trip at last CPU observation', -1, 'se.nr_migrations : 6', 'migrated inside sample'),
)


def fixture_stat(tid, cpu, *, ticks=1739842571, state='S', ppid=1, group=1):
    fields = ['0'] * 37
    fields[0] = state
    fields[1:4] = [str(ppid), str(group), str(group)]
    fields[19] = str(ticks)
    fields[36] = str(cpu)
    return f"{tid} (name with ) spaces) {' '.join(fields)}\n"


def task(proc, tid, cpu, **details):
    folder = proc / 'task' / str(tid)
    folder.mkdir(parents=True, exist_ok=True)
    line = fixture_stat(tid, cpu, **details)
    (folder / 'stat').write_text(line)
    (folder / 'comm').write_text('name with ) spaces\n')
    (folder / 'sched').write_text(COUNTER + '\n')
    (folder / 'schedstat').write_text('0 0 0\n')
    if str(tid) == proc.name:
        (proc / 'stat').write_text(line)


def worker_records(cpu='04'):
    return (b'[  0.000030] CPU 00| <5> cfg: provisioned 1 cores (0 guaranteed, 1 burstable, 0 spinning)\n'
            b'CPU 00| <5> cfg: task is best effort (BE)\n'
            b'CPU 00| <5> net: addr: 10.10.1.3\n'
            + f'[  0.010000] CPU {cpu}| <5> started control server on port 46\n'.encode())


def counter_failure(proc, pid, change_on, reading, *, last_observation, **details):
    task(proc, pid, 4, **details)
    sched = proc / 'task' / str(pid) / 'sched'

    def change_counter():
        if reading == 'se.nr_migrations : 6':
            task(proc, pid, 18, **details)
            task(proc, pid, 4, **details)
        if reading is None:
            sched.unlink()
        else:
            sched.write_text(reading + '\n')

    if change_on == 0:
        change_counter()
    observations = 0

    def affinity(tid):
        nonlocal observations
        if tid == 0:
            return {0}
        observations += 1
        if observations == (last_observation if change_on == -1 else change_on):
            change_counter()
        return {4}

    return affinity


def starter_functions(source, filename):
    # The starter uses a top-level argparse and lifecycle dispatch. Extract its
    # unmodified import and helper nodes for testing the actual generated code.
    tree = ast.parse(source, filename)
    body = [node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom, ast.FunctionDef))
            or (isinstance(node, ast.Assign)
                and all(isinstance(target, ast.Name) and target.id.isupper() for target in node.targets))]
    namespace = {}
    exec(compile(ast.Module(body=body, type_ignores=[]), filename, 'exec'), namespace)
    return namespace


class SmtProfileChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config = json.loads((INPUTS / 'config-input-digests.json').read_bytes())
        workers = json.loads((INPUTS / 'file-worker-inputs.json').read_bytes())
        archive = json.loads((INPUTS / 'share-profile.json').read_bytes())['templates']
        cls.pins = dict(zip(NAMES, [config[NAMES[0]], config[NAMES[1]], workers[NAMES[2]]]))
        for template, label in zip(NAMES, ('starter', 'service', 'worker')):
            if cls.pins[template] != archive[label]:
                raise ValueError(f'conflicting archived pins for {template}')
        cls.templates = {name: (INPUTS / 'inputs' / name).read_bytes() for name in NAMES}
        cls.sources = render(cls.templates, cls.pins)
        cls.foreground_configs = [
            node.value.value for node in ast.walk(ast.parse(cls.sources[OUTPUTS[1]]))
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
            and any(isinstance(target, ast.Name) and target.id == 'expected_config'
                    for target in node.targets)
        ]

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.start = starter_functions(self.sources[OUTPUTS[0]], OUTPUTS[0])
        self.host, self.worker = {}, {}
        for name, namespace in zip(OUTPUTS[1:], (self.host, self.worker)):
            namespace.update(__name__='smt_fixture', __file__=name)
            exec(compile(self.sources[name], name, 'exec'), namespace)

    def topology(self):
        (self.root / 'online').write_text('0-31\n')
        for core, siblings in ((2, (2, 18)), (3, (3, 19)), (4, (4, 20))):
            for cpu in siblings:
                directory = self.root / f'cpu{cpu}/topology'
                directory.mkdir(parents=True)
                (directory / 'thread_siblings_list').write_text(f'{siblings[0]},{siblings[1]}\n')
                (directory / 'core_id').write_text(f'{core}\n')
                (directory / 'physical_package_id').write_text('0\n')
        return self.start['check_topology']

    def test_exact_inputs_and_compilation(self):
        self.assertEqual(tuple(self.sources), OUTPUTS)
        self.assertEqual(render({key: data.decode() for key, data in self.templates.items()},
                                self.pins), self.sources)
        for name, source in self.sources.items():
            compile(source, name, 'exec')
            self.assertNotIn('from smt_profile', source)
        for name in NAMES:
            drifted = {**self.templates, name: self.templates[name] + b'\n'}
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'unapproved template bytes'):
                render(drifted, self.pins)
            with self.assertRaisesRegex(ValueError, 'approved stock template SHA-256'):
                render(drifted, {**self.pins, name: hashlib.sha256(drifted[name]).hexdigest()})
        with self.assertRaisesRegex(ValueError, 'exactly the three'):
            render({**self.templates, 'extra.py': b''}, self.pins)
        with self.assertRaisesRegex(ValueError, 'exactly the three'):
            render({}, self.pins)

    def test_topology_all_siblings_and_physical_ids(self):
        check = self.topology()
        witness = check(PLACEMENT, PLACEMENT['boot'], self.root)
        self.assertEqual(witness['ias_cpus'], [2, 3, 4, 18])
        self.assertEqual(set(witness['topology']), {2, 3, 4, 18, 19, 20})
        (self.root / 'cpu20/topology/core_id').write_text('3\n')
        with self.assertRaisesRegex(ValueError, 'physical core IDs'):
            check(PLACEMENT, PLACEMENT['boot'], self.root)
        with self.assertRaisesRegex(ValueError, 'wrong SMT server or boot'):
            check(PLACEMENT, 'another boot', self.root)
        with self.assertRaisesRegex(ValueError, 'original server CPU'):
            check(dict(PLACEMENT, cpus=[2, 3, 4, 18]), PLACEMENT['boot'], self.root)

    def test_failed_topology_precedes_address_transfer_or_any_unit_action(self):
        self.topology()
        # Reverse member must also attest to the same complete sibling set.
        (self.root / 'cpu18/topology/thread_siblings_list').write_text('2,18,20\n')
        placement = self.root / 'placement.json'
        placement.write_text(json.dumps({'server': PLACEMENT}))
        cpu_root = Path('/sys/devices/system/cpu')
        read_text = Path.read_text

        def read_fixture(path, *args, **kwargs):
            if path == Path('/proc/sys/kernel/random/boot_id'):
                return PLACEMENT['boot']
            if path.is_relative_to(cpu_root):
                path = self.root / path.relative_to(cpu_root)
            return read_text(path, *args, **kwargs)

        with (patch.object(sys, 'argv', [OUTPUTS[0], 'start', str(placement), 'server',
                                        '--launch-token', 'a' * 32]),
              patch.object(os, 'geteuid', return_value=0),
              patch.object(Path, 'read_text', read_fixture),
              patch.object(Path, 'open', autospec=True, side_effect=Path.open) as path_open,
              patch('subprocess.run') as run, patch.object(Path, 'mkdir') as mkdir,
              self.assertRaisesRegex(ValueError, 'wrong sibling set for CPU 18')):
            exec(compile(self.sources[OUTPUTS[0]], OUTPUTS[0], 'exec'), {})
        run.assert_not_called()
        mkdir.assert_not_called()
        self.assertTrue(all(call.kwargs.get('mode', 'r') == 'r' and len(call.args) == 1
                            for call in path_open.call_args_list))
        source = self.sources[OUTPUTS[0]]
        self.assertLess(source.index('topology = check_topology(h, boot)'),
                        source.index("with (state_dir/'address-transfer').open('x')"))
        self.assertIn("'/usr/bin/taskset','-c',','.join(map(str,cpus[:2])),str(exe),", source)

    def test_live_stock_scheduler_checks_in_all_three_outputs(self):
        proc = self.root / '321'
        task(proc, 321, 3)
        task(proc, 322, 2, ticks=1739842579)
        canonical = Path(PLACEMENT['root']) / 'baseline/lib/caladan/iokerneld'
        link = proc / 'exe'
        link.symlink_to(canonical)
        argv = os.fsencode('\0'.join([str(canonical), *ARGS]) + '\0')
        cmdline, environ = proc / 'cmdline', proc / 'environ'
        good_env = b'PATH=/usr/bin\0OTHER=CALADAN_SHARE_CONTROL\0'
        with patch.object(os, 'sched_getaffinity', create=True, side_effect=lambda tid: {3} if tid == 321 else {2}):
            for namespace in (self.start, self.host, self.worker):
                check = namespace['stock_scheduler']
                cmdline.write_bytes(argv)
                environ.write_bytes(good_env)
                witness = check(proc)
                self.assertEqual(witness['start_ticks'], 1739842571)
                self.assertEqual(witness['threads']['322']['start_ticks'], 1739842579)
                for wrong in (argv.replace(b'2,3,4,18', b'2,3,4'), argv + b'\0',
                              argv.replace(b'noht', b'ht'), argv.replace(b'nobw', b'bw')):
                    cmdline.write_bytes(wrong)
                    with self.assertRaisesRegex(ValueError, 'scheduler argv'):
                        check(proc)
                cmdline.write_bytes(argv)
                for opt_in in (b'CALADAN_SHARE_CONTROL=0\0', b'CALADAN_SHARE_CONTROL=\0'):
                    environ.write_bytes(good_env + opt_in)
                    with self.assertRaisesRegex(ValueError, 'CALADAN_SHARE_CONTROL'):
                        check(proc)
                environ.write_bytes(good_env)
                link.unlink()
                link.symlink_to(self.root / 'patched/iokerneld')
                with self.assertRaisesRegex(ValueError, 'scheduler executable'):
                    check(proc)
                link.unlink()
                link.symlink_to(canonical)
        with patch.object(os, 'sched_getaffinity', create=True, return_value={2, 3}):
            with self.assertRaisesRegex(ValueError, 'thread affinity'):
                self.start['stock_scheduler'](proc)

    def test_stock_file_must_match_staged_digest(self):
        binary = self.root / 'iokerneld'
        binary.write_bytes(b'fixture stock binary')
        self.start['STOCK_IO'] = binary
        digest = hashlib.sha256(binary.read_bytes()).hexdigest()
        self.start['stock_file_digest'](binary, digest)
        binary.write_bytes(b'fixture patched binary')
        with self.assertRaisesRegex(ValueError, 'binary differs from staged pin'):
            self.start['stock_file_digest'](binary, digest)

    def test_worker_rejects_invalid_duplicate_and_stale_control_markers(self):
        parse = self.worker['registration']
        for cpu in ('04', '18'):
            records = worker_records(cpu)
            self.assertEqual(len(parse(records)), 4)
            self.assertIn(f'CPU {cpu}|', parse(records)['control'])
        records = worker_records()
        config, _, tail = records.rpartition(b'\n[ ')
        config += b'\n'
        control = b'[ ' + tail
        self.assertNotIn('control', parse(config + control[:-1]))
        for bad in (control.replace(b'04', b'00'), control.replace(b'04', b'02'),
                    control.replace(b'46', b'42'), control.replace(b'<5>', b'<3>'),
                    control.replace(b'started', b'failed to start'), b'fake ' + control):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, 'invalid control'):
                parse(config + bad)
        for bad in (control, worker_records('18').splitlines()[-1] + b'\n'):
            with self.assertRaisesRegex(ValueError, 'duplicate control'):
                parse(records + bad, final=True)
        with self.assertRaisesRegex(ValueError, 'precedes runtime registration'):
            parse(control + config)
        with self.assertRaisesRegex(ValueError, 'unterminated registration'):
            parse(records + control[:-1], final=True)
        with self.assertRaisesRegex(ValueError, 'duplicate provisioned'):
            parse(records + records.splitlines()[0] + b'\n')

    def test_foreground_registration_config_and_task_samples(self):
        log = self.root / 'service.log'
        log.write_bytes(b'CPU 00| <5> cfg: provisioned 1 cores (1 guaranteed, 0 burstable, 0 spinning)\n'
                        b'CPU 00| <5> addr: 10.10.1.1\n')
        self.assertIsNone(self.host['foreground_registration'](log))
        with log.open('ab') as stream:
            stream.write(b'CPU 18| <5> started control server on port 42\n')
        registered = self.host['foreground_registration'](log)
        self.assertIsNotNone(registered)
        self.assertIn('foreground-smt.config', self.sources[OUTPUTS[1]])
        self.assertNotIn('foreground-hw50.config', self.sources[OUTPUTS[1]])
        pins = json.loads((INPUTS / 'config-input-digests.json').read_bytes())
        self.assertEqual([hashlib.sha256(config.encode()).hexdigest() for config in self.foreground_configs],
                         [pins['foreground-hw50.config']])

        self.host['PROC'] = self.root
        child = SimpleNamespace(pid=321)
        proc = self.root / '321'
        sample = self.host['foreground_sample']
        with patch.object(os, 'sched_getaffinity', create=True) as affinity:
            affinity.return_value = {0}
            task(proc, child.pid, 0)
            out = io.StringIO()
            data = sample(child, '', None, out)
            self.assertEqual(data['placement_phase'], 'pre_registration')
            self.assertNotIn('app_cpu', data)
            raw_thread = json.loads(out.getvalue())['threads']['321']
            self.assertEqual(raw_thread['cpus'], [0])
            self.assertEqual(raw_thread['stat'], fixture_stat(321, 0))
            with self.assertRaisesRegex(ValueError, 'last CPU is outside'):
                sample(child, '', registered, io.StringIO())
            for cpu in (4, 18):
                task(proc, child.pid, cpu)
                affinity.return_value = {cpu}
                out = io.StringIO()
                data = sample(child, '', registered, out)
                self.assertEqual(data['app_cpu'], cpu)
                raw = json.loads(out.getvalue())
                self.assertEqual(raw['threads']['321']['cpus'], [cpu])
                for boundary in ('placement_before', 'placement_after'):
                    self.assertEqual(raw[boundary]['321']['migration_raw'], [COUNTER])
                    self.assertEqual(raw[boundary]['321']['migrations'], 4)
            task(proc, 322, 0)
            affinity.side_effect = lambda tid: {18} if tid == child.pid else {0}
            out = io.StringIO()
            with self.assertRaisesRegex(ValueError, 'guest placement'):
                sample(child, '', registered, out)
            self.assertEqual(json.loads(out.getvalue())['placement_before']['322']['cpus'], [0])
            affinity.side_effect = lambda tid: {4, 18}
            with self.assertRaisesRegex(ValueError, 'guest placement'):
                sample(child, '', registered, io.StringIO())

    def worker_fixture(self, proc):
        scheduler = self.root / '322'
        task(scheduler, 322, 3)
        task(proc, int(proc.name), 4, ppid=os.getpid(), group=int(proc.name))
        (proc / 'cmdline').write_bytes(b'runtime\0config\0')
        (proc / 'status').write_text('Uid:\t1000\t1000\t1000\t1000\nGid:\t1000\t1000\t1000\t1000\n')
        (proc / 'maps').write_text('guest maps\n')
        image = dict(path='/fixture/runtime', sha256='test', device=[1, 2], inode=3)
        host = SimpleNamespace(PROC=self.root, ROOT=self.root, read=Path.read_text,
                               regular=lambda path: path.open('rb'), check_exe=lambda *a, **k: image,
                               child_exited=lambda _: False, STOP_AT=300)
        user = SimpleNamespace(pw_uid=1000)
        receipt = dict(argv=['runtime', 'config'], child=dict(start_ticks=1739842571),
                       software=dict(files=dict(runtime=image)), scheduler=dict(pid=322, start_ticks=1739842571))
        return host, user, receipt

    def test_worker_live_sample_identity_policy_and_migration(self):
        pid = 321
        proc = self.root / str(pid)
        child = SimpleNamespace(pid=pid)
        guard = dict(ppid=os.getpid(), group=pid)
        host, user, receipt = self.worker_fixture(proc)
        run = self.worker['live_sample']
        registered = self.worker['registration'](worker_records())
        fake_other = getattr(os, 'SCHED_OTHER', 0)
        with (patch.object(os, 'SCHED_OTHER', fake_other, create=True),
              patch.object(os, 'sched_getscheduler', create=True, return_value=fake_other) as policy,
              patch.object(os, 'sched_getaffinity', create=True) as affinity,
              patch.dict(self.worker, verify_maps=lambda *a: {'worker': 'pinned'})):
            for cpu in (4, 18):
                task(proc, pid, cpu, **guard)
                affinity.return_value = {cpu}
                raw = {}
                result = run(host, child, proc, dict(receipt), registered, user, raw)
                self.assertEqual(result['cpus'], [cpu])
                for boundary in ('placement_before', 'placement_after'):
                    self.assertEqual(raw[boundary][str(pid)]['cpus'], [cpu])
                    self.assertEqual(raw[boundary][str(pid)]['migration_raw'], [COUNTER])
                    self.assertEqual(raw[boundary][str(pid)]['migrations'], 4)
            affinity.return_value = {4, 18}
            with self.assertRaisesRegex(ValueError, 'guest placement'):
                run(host, child, proc, dict(receipt), registered, user, {})
            affinity.return_value = {18}
            policy.return_value = fake_other + 1
            with self.assertRaisesRegex(ValueError, 'scheduling policy'):
                run(host, child, proc, dict(receipt), registered, user, {})
            policy.return_value = fake_other
            with self.assertRaisesRegex(ValueError, 'child start time'):
                run(host, child, proc, dict(receipt, child={'start_ticks': 4}), registered, user, {})

            def migrate(*args):
                task(proc, pid, 4, **guard)
                affinity.return_value = {4}
                return {'worker': 'pinned'}

            raw = {}
            with patch.dict(self.worker, verify_maps=migrate):
                with self.assertRaisesRegex(ValueError, 'guest placement changed'):
                    run(host, child, proc, dict(receipt), registered, user, raw)
            self.assertEqual(raw['placement_before'][str(pid)]['cpus'], [18])
            self.assertEqual(raw['placement_after'][str(pid)]['cpus'], [4])

            sched = proc / 'task' / str(pid) / 'sched'
            sched.write_text('se.nr_migrations : 4\n')

            def migrate_and_return(*args):
                sched.write_text('se.nr_migrations : 6\n')
                return {'worker': 'pinned'}

            with (patch.dict(self.worker, verify_maps=migrate_and_return),
                  self.assertRaisesRegex(ValueError, 'migrated inside sample')):
                run(host, child, proc, dict(receipt), registered, user, {})

    def assert_failed_counter_receipt(self, raw, change_on, reading):
        boundary = 'placement_before' if change_on == 0 else 'placement_after'
        counter = raw[boundary]['321']
        if reading is None:
            self.assertIn('No such file', counter['migration_read_error'])
        else:
            expected = [reading] if reading.startswith('se.nr_migrations') else []
            self.assertEqual(counter['migration_raw'], expected)
        if reading == 'se.nr_migrations : 6':
            before = raw['placement_before']['321']
            self.assertEqual(before['migration_raw'], [COUNTER])
            self.assertEqual((before['migrations'], counter['migrations']), (4, 6))
            self.assertEqual((before['cpu'], counter['cpu']), (4, 4))
            self.assertEqual((before['cpus'], counter['cpus']), ([4], [4]))

    @contextmanager
    def foreground_main_fixture(self):
        child = SimpleNamespace(pid=321, returncode=0)
        proc = self.root / str(child.pid)
        base = self.root / 'followup'
        base.mkdir()
        (base / 'foreground-smt.config').write_text(self.foreground_configs[0])
        (base / 'software.json').write_text(json.dumps({'libevent.so': 'digest'}))
        runtime = self.root / self.host['RUNTIME']
        runtime.parent.mkdir(parents=True)
        runtime.touch()
        proc.mkdir()
        (proc / 'exe').symlink_to(runtime)
        (proc / 'maps').write_text(f"{self.host['GUEST_START']:x}-{self.host['GUEST_END']:x}"
                                   ' ---p 00000000 00:00 0\n')
        boot_id = self.root / 'sys/kernel/random/boot_id'
        boot_id.parent.mkdir(parents=True)
        boot_id.write_text(PLACEMENT['boot'])
        phase = dict(iokernel=dict(pid=322, path=str(self.host['STOCK_IO']), sha256='digest'))
        fake_time = SimpleNamespace(time=lambda: 100, time_ns=lambda: 100_000_000_000,
                                    monotonic=lambda: 1, monotonic_ns=lambda: 1,
                                    sleep=lambda _: self.fail('failed foreground sample continued'))

        def spawn(_cmd, *, stdout, **_kwargs):
            stdout.write('CPU 00| <5> cfg: provisioned 1 cores (1 guaranteed, 0 burstable, 0 spinning)\n'
                         'CPU 00| <5> addr: 10.10.1.1\n'
                         'CPU 04| <5> started control server on port 42\n')
            stdout.flush()
            return child

        with (patch('subprocess.Popen', side_effect=spawn), patch('signal.signal'),
              patch('pwd.getpwnam', return_value=SimpleNamespace(pw_uid=1000, pw_gid=1000)),
              patch.object(os, 'geteuid', return_value=0), patch.dict(
                  self.host, ROOT=self.root, SMT_ROOT=self.root, PROC=self.root, time=fake_time,
                  LAUNCH_AT=200, STOP_AT=300, machine=dict, host_phase=lambda *a: phase,
                  staged_digest=lambda *_: 'digest', file_identity=lambda _: {'sha256': 'digest'},
                  stock_scheduler=lambda _: {'argv': ARGS},
                  check_exe=lambda _, path, *a, **k: {'path': str(path)},
                  verify_maps=lambda *a, **k: {}, child_exited=lambda _: False, terminate=lambda _: None)):
            yield base / 'services', proc, child

    def test_bad_counters_cannot_publish_foreground_readiness(self):
        with self.foreground_main_fixture() as (services, proc, child):
            for index, (label, change_on, reading, error) in enumerate(COUNTER_FAILURES):
                with self.subTest(label=label):
                    affinity = counter_failure(proc, child.pid, change_on, reading, last_observation=3)
                    instance = f'counter-{index}'
                    with (patch.object(os, 'sched_getaffinity', create=True, side_effect=affinity),
                          patch.object(sys, 'argv', [OUTPUTS[1], 'junction', instance, '42001', '10']),
                          self.assertRaisesRegex((OSError, ValueError), error)):
                        self.host['main']()
                    folder = services / instance
                    self.assertFalse((folder / 'verified-server.json').exists())
                    self.assertFalse(json.loads((folder / 'stop.json').read_text())['verified'])
                    raw = json.loads((folder / 'task-samples.jsonl').read_text())
                    self.assertNotIn('app_cpu', raw)
                    self.assertRegex(raw['placement_error'], error)
                    self.assert_failed_counter_receipt(raw, change_on, reading)

    def test_extra_foreground_thread_cannot_publish_readiness(self):
        with self.foreground_main_fixture() as (services, proc, child):
            task(proc, child.pid, 4)
            task(proc, 322, 4, ticks=1739842572)
            instance = 'extra-thread'
            with (patch.object(os, 'sched_getaffinity', create=True,
                               side_effect=lambda tid: {0} if tid == 0 else {4}),
                  patch.object(sys, 'argv', [OUTPUTS[1], 'junction', instance, '42001', '10']),
                  self.assertRaisesRegex(ValueError, 'registered foreground task set')):
                self.host['main']()

            folder = services / instance
            self.assertFalse((folder / 'verified-server.json').exists())
            self.assertFalse(json.loads((folder / 'stop.json').read_text())['verified'])
            raw = json.loads((folder / 'task-samples.jsonl').read_text())
            self.assertEqual(raw['placement_phase'], 'registered')
            self.assertNotIn('app_cpu', raw)
            self.assertIn('registered foreground task set', raw['placement_error'])
            for sample in ('threads', 'placement_before', 'placement_after'):
                self.assertEqual(set(raw[sample]), {'321', '322'})
            for tid, ticks in [('321', 1739842571), ('322', 1739842572)]:
                self.assertEqual(raw['threads'][tid]['cpus'], [4])
                self.assertEqual(raw['threads'][tid]['stat'], fixture_stat(tid, 4, ticks=ticks))
                for boundary in ('placement_before', 'placement_after'):
                    record = raw[boundary][tid]
                    self.assertEqual((record['cpu'], record['cpus'], record['start_ticks']), (4, [4], ticks))
                    self.assertEqual((record['migration_raw'], record['migrations']), ([COUNTER], 4))

    def test_bad_counters_cannot_publish_worker_readiness(self):
        child = SimpleNamespace(pid=321)
        proc = self.root / str(child.pid)
        host, user, template = self.worker_fixture(proc)
        publications = []
        host.dump = lambda *args: publications.append(args)
        fake_time = SimpleNamespace(time=lambda: 100,
                                    sleep=lambda _: self.fail('failed worker sample continued'))

        def drain(_reader, _path, captured):
            captured.extend(worker_records())

        fake_other = getattr(os, 'SCHED_OTHER', 0)
        with (patch.object(os, 'SCHED_OTHER', fake_other, create=True),
              patch.object(os, 'sched_getscheduler', create=True, return_value=fake_other),
              patch.dict(self.worker, time=fake_time, monotonic=lambda: 1, drain=drain,
                         verify_maps=lambda *a: {'worker': 'pinned'})):
            for label, change_on, reading, error in COUNTER_FAILURES:
                with self.subTest(label=label):
                    affinity = counter_failure(proc, child.pid, change_on, reading, last_observation=2,
                                               ppid=os.getpid(), group=child.pid)
                    receipt = dict(template, launch_host_ns=0, launch_wall=100, seconds=2)
                    samples, placement_log = io.StringIO(), io.StringIO()
                    with patch.object(os, 'sched_getaffinity', create=True, side_effect=affinity):
                        reason = self.worker['monitor'](host, child, self.root, user, None, bytearray(),
                                                        samples, placement_log, receipt, lambda: None)
                    self.assertEqual(reason, 'live_verification_failed')
                    self.assertNotIn('first_verified_ready_host_ns', receipt)
                    self.assertNotIn('last_live_host_ns', receipt)
                    self.assertEqual(publications, [])
                    self.assertEqual(samples.getvalue(), '')
                    raw = json.loads(placement_log.getvalue())
                    self.assertFalse(raw['verified'])
                    self.assertNotIn('cpus', raw)
                    self.assertRegex(raw['error'], error)
                    self.assert_failed_counter_receipt(raw, change_on, reading)

    def test_live_duplicate_revokes_worker_registration_after_readiness(self):
        host = SimpleNamespace(PROC=self.root, STOP_AT=300, child_exited=lambda _: False,
                               dump=lambda *args: None)
        child = SimpleNamespace(pid=321)
        receipt = dict(launch_host_ns=0, launch_wall=100, seconds=2)
        log = worker_records('18')
        chunks = iter((log, log.splitlines()[-1] + b'\n'))

        def drain(_reader, _path, captured):
            captured.extend(next(chunks))

        def live(_host, _child, _proc, record, registered, _user, placement):
            record.update(registration=registered, mapped={})
            placement['placement_before'] = {'321': {'cpus': [18]}}
            return dict(host_ns=1, cpus=[18])

        raw = io.StringIO()
        fake_time = SimpleNamespace(time=lambda: 100, sleep=lambda _: None)
        with patch.dict(self.worker, time=fake_time, monotonic=lambda: 1, drain=drain,
                        live_sample=live):
            reason = self.worker['monitor'](host, child, self.root, None, None,
                                            bytearray(), io.StringIO(), raw, receipt, lambda: None)
        self.assertEqual(reason, 'live_verification_failed')
        self.assertIn('duplicate control', receipt['error'])
        self.assertEqual(receipt['first_verified_ready_host_ns'], 1)
        self.assertEqual(json.loads(raw.getvalue())['placement_before']['321']['cpus'], [18])

    def test_duplicate_seen_only_in_final_archive_invalidates_worker_receipt(self):
        child = SimpleNamespace(pid=321, returncode=0)
        host = SimpleNamespace(PROC=self.root, ROOT=self.root, LAUNCH_AT=200, STOP_AT=300,
                               child_exited=lambda _: True, dump=lambda *args: None,
                               terminate=lambda _: None)
        record = worker_records()
        receipt = dict(seconds=2, argv=['runtime'], env={})

        def monitor(_host, _child, _evidence, _user, _reader, _captured,
                    _samples, _placement_log, receipt, _caught_signal):
            receipt.update(registration=self.worker['registration'](record),
                           first_verified_ready_host_ns=4)
            return 'child_exit'

        def collect(_evidence, archived, receipt):
            self.assertTrue(archived.startswith(record))
            receipt['work'] = {'units': 1}

        fake_time = SimpleNamespace(time=lambda: 100)
        archive = record + record.splitlines()[-1] + b'\n'
        with (patch('subprocess.Popen', return_value=child),
              patch.dict(self.worker, time=fake_time, monotonic=lambda: 10, monitor=monitor,
                         proc_stat=lambda *args: {'start_ticks': 1},
                         archive_log=lambda *args: archive, collect=collect)):
            self.worker['supervise'](host, self.root, None, io.BytesIO(), None, io.StringIO(),
                                     io.StringIO(), receipt, lambda: None, self.root)
        self.assertIn('duplicate control', receipt['registration_error'])
        self.assertFalse(receipt['ok'])


if __name__ == '__main__':
    unittest.main()

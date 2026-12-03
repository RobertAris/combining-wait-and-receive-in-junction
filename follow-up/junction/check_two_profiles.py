"""Offline behavioral checks against both derivatives of the frozen templates."""

import ast
from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import types
import unittest
from unittest.mock import Mock

from two_profiles import SHARE_DIGEST, STOCK_DIGEST, TEMPLATE_PINS, render


FIXTURES = (Path(__file__).resolve().parents[2] /
            'artifacts/extension-2026-12-02/burst/junction-focus')
CANDIDATE = '1c' * 32
MODES = {'twocore': CANDIDATE, 'stockmask': STOCK_DIGEST}
UNIT_GROUP = '/system.slice/junction-physical-dec02-extra-329924.service'


def as_module(name, source, before=None):
    # The starter and namespace/mapping helpers have top-level entry points.
    # Load only their definitions. The test runner never invokes host commands.
    module = types.ModuleType(name)
    if before is not None:
        source = source.split(before, 1)[0]
    exec(compile(source, name, 'exec'), module.__dict__)
    return module


def task_stat(pid, cpu, ticks, state='S', *, parent=0, session=0):
    row = ['0'] * 37
    row[:4] = [state, str(parent), str(session), str(session)]
    row[19], row[36] = str(ticks), str(cpu)
    return f'{pid} (fixture worker) ' + ' '.join(row) + '\n'


class Profiles(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.templates = {p.name: p.read_text(encoding='utf-8')
                         for p in (FIXTURES / 'shared-install').glob('*.py')}
        cls.spec = json.loads((FIXTURES / 'share-profile.json').read_text(encoding='utf-8'))
        cls.rendered = {mode: render(mode, digest, cls.templates, cls.spec)
                        for mode, digest in MODES.items()}

    def setup_arm(self, mode):
        self.mode = mode
        self.files = self.rendered[mode]
        self.host = as_module(f'host_{mode}', self.files[f'host_{mode}.py'])
        self.worker = as_module(f'worker_{mode}', self.files[f'guest_file_{mode}_1.py'])
        self.starter = as_module(f'start_{mode}', self.files[f'start_{mode}.py'], '\nap = argparse.')
        self.record = as_module(f'record_{mode}', self.files[f'record_{mode}.py'], '\nboot, pid, ticks =')
        self.isolate = as_module(f'isolate_{mode}', self.files[f'isolate_{mode}.py'], '\nserver=Path(')
        self.affinities = {0: {0}, 10: {3}, 11: {3}, 20: {4}, 21: {4}}
        self.policies = {10: 0, 11: 0}
        self.host_os = types.SimpleNamespace(
            **{key: getattr(os, key) for key in ('fsdecode', 'readlink', 'open', 'close',
                                                  'write', 'fstat', 'fdopen', 'major', 'minor',
                                                  'O_RDONLY', 'O_NONBLOCK', 'O_DIRECTORY',
                                                  'O_NOFOLLOW', 'O_WRONLY')},
            SCHED_OTHER=0, sched_getaffinity=lambda tid: self.affinities[tid].copy(),
            sched_getscheduler=lambda tid: self.policies[tid], getpid=lambda: 20,
            sched_setaffinity=Mock(side_effect=self.set_affinity),
        )

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.proc = self.root / 'proc'
        self.group = self.root / ('sys/fs/cgroup' + UNIT_GROUP)
        self.cpu = self.root / 'sys/devices/system/cpu'
        self.group.mkdir(parents=True)
        self.effective = self.group / 'cpuset.cpus.effective'
        self.effective.write_text('3-4\n')
        self.procs_file = self.group / 'cgroup.procs'
        self.procs_file.write_bytes(b'')
        for cpu, siblings in [(3, '3,131'), (4, '4,132')]:
            topology = self.cpu / f'cpu{cpu}/topology'
            topology.mkdir(parents=True)
            (topology / 'thread_siblings_list').write_text(siblings + '\n')
        for module in (self.host, self.starter, self.isolate, self.record):
            module.os = self.host_os
            module.CGROUP_DIR = self.group
            module.CPU_SYSFS = self.cpu
        self.host.PROC = self.proc
        self.host.ROOT = self.root
        self.host.time = types.SimpleNamespace(time=lambda: 0)

        self.scheduler = self.proc / '10'
        self.guest = self.proc / '20'
        self.add_process(self.scheduler, cpu=3, ticks=100, helper=11)
        self.add_process(self.guest, cpu=4, ticks=200, helper=21)
        self.image = self.root / self.host.IOKERNEL
        self.image.parent.mkdir(parents=True)
        self.image.write_bytes(b'\x7fELF' + b'fixture scheduler\n')
        # The loader, manifest, and render tests check real hashes. This fake
        # ELF needs its own pin to exercise the unmodified live identity code.
        (self.scheduler / 'exe').symlink_to(self.image)
        argv = self.host.scheduler_argv(self.image)
        (self.scheduler / 'cmdline').write_bytes(os.fsencode('\0'.join(argv)) + b'\0')
        (self.scheduler / 'environ').write_bytes(b'PATH=/bin\0CALADAN_SHARE_CONTROL=1\0')
        for module in (self.host, self.starter, self.record):
            module.CANDIDATE_SHA = hashlib.sha256(self.image.read_bytes()).hexdigest()

    def set_affinity(self, tid, cpus):
        self.assertEqual(tid, 0)
        self.affinities[tid] = set(cpus)
        self.affinities[self.host_os.getpid()] = set(cpus)

    def member(self, path, group=UNIT_GROUP):
        (path / 'cgroup').write_text(f'0::{group}\n')

    def add_process(self, path, *, cpu, ticks, helper):
        (path / 'task').mkdir(parents=True)
        (path / 'stat').write_text(task_stat(path.name, cpu, ticks))
        self.member(path)
        for tid, start in [(int(path.name), ticks), (helper, ticks + 1)]:
            task = path / 'task' / str(tid)
            task.mkdir()
            (task / 'stat').write_text(task_stat(tid, cpu, start))
            (task / 'comm').write_text(f'task-{tid}\n')
            self.member(task)

    def scheduler_sample(self):
        return self.host.scheduler_sample(self.scheduler, self.image)

    def test_registered_guest_cpu_belongs_to_reservation(self):
        for mode in MODES:
            worker = as_module(mode, self.rendered[mode][f'guest_file_{mode}_1.py'])
            prefix = (b'cfg: provisioned 1 cores (0 guaranteed, 1 burstable, 0 spinning)\n'
                      b'cfg: task is best effort (BE)\naddr: ' + worker.GUEST_IP.encode() + b'\n')
            valid = f'CPU 04| <5> started control server on port {worker.CONTROL_PORT}\n'.encode()
            wrong = valid.replace(b'CPU 04', b'CPU 02')
            self.assertEqual(set(worker.registration(prefix + valid)), {'provisioned','priority','address','control'})
            for log in (wrong, wrong + valid, valid + wrong):
                with self.assertRaisesRegex(ValueError, 'disallowed CPU'):
                    worker.registration(prefix + log)

    def test_render_and_hash_closure(self):
        for mode, digest in MODES.items():
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                files = self.rendered[mode]
                names = [f'host_{mode}.py', f'host_{mode}base.py', f'guest_file_{mode}_1.py',
                         f'start_{mode}.py', f'isolate_{mode}.py', f'record_{mode}.py']
                self.assertEqual(set(files), set(names))
                self.assertEqual(files, render(mode, digest, dict(reversed(list(self.templates.items()))), self.spec))
                for name, source in files.items():
                    compile(source, name, 'exec')
                    self.assertNotIn(SHARE_DIGEST, source)
                    self.assertNotIn('share-software.json', source)
                    self.assertNotIn('foreground-shared.config', source)
                    for old in TEMPLATE_PINS:
                        self.assertNotIn(old, source)
                    (Path(tmp) / name).write_text(source, encoding='utf-8')

                worker_path = Path(tmp) / names[2]
                worker = as_module(names[2], files[names[2]])
                base = worker.load_host(worker_path)
                self.assertEqual(base.CANDIDATE_SHA, digest)
                self.assertEqual(base.IOKERNEL, f'followup/shared-control/{digest}/iokerneld')
                self.assertEqual(worker.IAS_ARGS, base.scheduler_argv(Path('/iokerneld'))[1:])
                with (Path(tmp) / names[1]).open('a') as source:
                    source.write('\n# altered after rendering\n')
                with self.assertRaisesRegex(ValueError, 'SHA-256 mismatch'):
                    worker.load_host(worker_path)

                starter = as_module(names[3], files[names[3]], '\nap = argparse.')
                for attr, name in [('ISOLATE_SHA', names[4]), ('RECORD_SHA', names[5])]:
                    helper = Path(tmp).resolve() / name
                    starter.pinned_bytes(helper, getattr(starter, attr))
                    helper.write_text('# stale helper\n')
                    with self.assertRaisesRegex(ValueError, 'bad staged digest'):
                        starter.pinned_bytes(helper, getattr(starter, attr))

                self.assertIn(f'foreground-{mode}.config', files[names[0]])
                self.assertIn(f'{mode}-software.json', files[names[0]])
                self.assertIn('2026-12-03T07:15:00-05:00', files[names[0]])
                self.assertIn('2026-12-03T07:30:00-05:00', files[names[0]])
                self.assertEqual(files[names[3]].count('1796300100'), 3)
                self.assertIn("STOP_AT - 5", files[names[0]])
                self.assertIn("host.STOP_AT - CLEANUP", files[names[2]])
                self.assertIn("return_address()", files[names[3]])
                self.assertIn("expected shared IAS opt-in", files[names[4]])

    def test_reject_bad_template_inputs(self):
        bad_inputs = [
            ('mode', 'shared', CANDIDATE, self.templates, self.spec),
            ('digest', 'twocore', 'x' * 64, self.templates, self.spec),
            ('case', 'twocore', CANDIDATE.upper(), self.templates, self.spec),
            ('stock in candidate', 'twocore', STOCK_DIGEST, self.templates, self.spec),
            ('shared in candidate', 'twocore', SHARE_DIGEST, self.templates, self.spec),
            ('candidate in stock', 'stockmask', CANDIDATE, self.templates, self.spec),
            ('relabeled profile', 'twocore', CANDIDATE, self.templates, {**self.spec, 'digest': CANDIDATE}),
        ]
        missing = dict(self.templates)
        del missing['record_shared.py']
        bad_inputs.extend([
            ('missing input', 'twocore', CANDIDATE, missing, self.spec),
            ('extra input', 'twocore', CANDIDATE, {**self.templates, 'extra.py': ''}, self.spec),
        ])
        for label, source in [
            ('cross-shape', self.templates['host_sharedbase.py']),
            ('missing guard', self.templates['host_shared.py'].replace('time.time() >= LAUNCH_AT', 'False')),
        ]:
            key = 'host_shared.py'
            forged_spec = deepcopy(self.spec)
            forged_spec['pins'][key] = hashlib.sha256(source.encode()).hexdigest()
            bad_inputs.append((label, 'twocore', CANDIDATE, {**self.templates, key: source}, forged_spec))
        for label, mode, digest, templates, spec in bad_inputs:
            with self.subTest(case=label), self.assertRaises(ValueError):
                render(mode, digest, templates, spec)

    def test_overlay_pins_stock_and_each_arm_separately(self):
        for mode, digest in MODES.items():
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                followup = root / 'followup'
                followup.mkdir()
                host = as_module(f'host_{mode}', self.rendered[mode][f'host_{mode}.py'])
                original = {str(root / 'baseline/bin/iokerneld'): STOCK_DIGEST}
                (followup / 'software.json').write_text(json.dumps(original))
                overlay = followup / f'{mode}-software.json'
                armed = {**original, str(root / host.IOKERNEL): digest}
                (followup / 'share-software.json').write_text(json.dumps(armed))
                with self.assertRaises(FileNotFoundError):
                    host.shared_manifest(root)
                overlay.write_text(json.dumps(armed))
                pins, evidence = host.shared_manifest(root)
                self.assertEqual(pins, armed)
                self.assertEqual(evidence[0]['path'], str(overlay))
                overlay.write_text(json.dumps({**armed, str(root / host.IOKERNEL): SHARE_DIGEST}))
                with self.assertRaisesRegex(ValueError, 'incorrect overlay manifest'):
                    host.shared_manifest(root)

    def test_systemd_argv_and_startup_log(self):
        for mode, logical, control in [('twocore', '3,4', 3), ('stockmask', '2,3,4', 2)]:
            with self.subTest(mode=mode):
                self.setup_arm(mode)
                self.starter.__dict__.update(
                    unit=self.starter.UNIT, expiry=2000, lib=Path('/staged/lib'),
                    launch_description='fixture token', out=self.root / 'start.log', exe=self.image,
                    time=types.SimpleNamespace(time=lambda: 0),
                    helper_command=lambda name, digest: ['fixture-loader', name, digest],
                )
                tree = ast.parse(self.files[f'start_{mode}.py'])
                assign = next(node for node in ast.walk(tree) if isinstance(node, ast.Assign)
                              and any(isinstance(target, ast.Name) and target.id == 'cmd'
                                      for target in node.targets))
                command = eval(compile(ast.Expression(assign.value), '<launch argv>', 'eval'),
                               self.starter.__dict__)
                self.assertEqual(command[:4], ['systemd-run', '--collect',
                    '--unit=junction-physical-dec02-extra-329924', '--slice=system.slice'])
                self.assertIn('--property=AllowedCPUs=3-4', command)
                self.assertIn('--property=KillMode=control-group', command)
                self.assertEqual(command[-13:], ['/usr/bin/taskset', '-c', '3',
                    str(self.image), 'ias', 'nobw', 'noht', 'noidlefastwake', 'numanode', '-1',
                    logical, 'nicpci', '0000:41:00.0'])
                self.assertEqual(command[-10:], self.isolate.scheduler_argv(self.image))
                self.starter.h = {'bdf': '0000:41:00.0'}
                self.starter.run = Mock(return_value='not-found')
                self.starter.root = self.root
                self.starter.shared_manifest = Mock()
                self.starter.pinned_bytes = Mock()
                self.starter.candidate_identity = Mock(return_value='pinned')
                with self.assertRaisesRegex(ValueError, 'CPU list or NIC'):
                    self.starter.start_preflight(self.image, [3, 4])
                self.starter.run.assert_not_called()
                with self.assertRaisesRegex(ValueError, 'already in use'):
                    self.starter.start_preflight(self.image, [2, 3, 4])
                self.starter.CGROUP_DIR = self.group.with_name('absent-fixture')
                self.assertEqual(self.starter.start_preflight(self.image, [2, 3, 4]), 'pinned')

                good = ('dpdk: driver: net_mlx5 port 0 MAC: aa bb cc dd ee ff\n'
                        f'sched: dataplane on 3, control on {control}\n'
                        'main: core 3 running dataplane\n')
                verify = self.starter.verify_start_log
                verify(good, 'fixture.log', 'aa:bb:cc:dd:ee:ff')
                for bad in [good.replace(f'control on {control}', f'control on {5-control}'),
                            good + f'sched: dataplane on 3, control on {control}\n']:
                    with self.assertRaisesRegex(ValueError, 'unexpected scheduler CPUs'):
                        verify(bad, 'fixture.log', 'aa:bb:cc:dd:ee:ff')
                with self.assertRaises(AssertionError):
                    verify(good.replace('main: core 3', 'main: core 4'), 'fixture.log', 'aa:bb:cc:dd:ee:ff')

    def test_failed_stock_start_rolls_back_with_broken_stderr(self):
        self.setup_arm('stockmask')
        tree = ast.parse(self.files['start_stockmask.py'])
        rollback = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                        and node.name == 'return_address')
        handler = next(node for node in ast.walk(tree) if isinstance(node, ast.ExceptHandler)
                       and isinstance(node.body[0], ast.If)
                       and isinstance(node.body[0].test, ast.Name)
                       and node.body[0].test.id == 'transferred')
        failure = ast.Raise(exc=ast.Name(id='failure', ctx=ast.Load()), cause=None)
        attempt = ast.Try(body=[failure], handlers=[handler], orelse=[], finalbody=[])
        env = self.starter.__dict__
        exec(compile(ast.Module(body=[rollback], type_ignores=[]), '<rollback>', 'exec'), env)
        restore = Mock(wraps=self.starter.return_address)
        stderr = Mock()

        def broken_pipe(_):
            restore.assert_called_once_with()
            self.assertFalse(marker.exists())
            raise BrokenPipeError('closed stderr pipe')

        stderr.write.side_effect = broken_pipe
        marker = self.root / 'address-transfer'
        marker.write_text('fixture-token\n')
        address = {'local': '192.0.2.1'}
        (self.root / 'original.json').write_text(json.dumps(dict(addresses=[address], routes=[])))
        out = self.root / 'start.log'
        original_log = b'stock iokerneld rejected startup\n'
        out.write_bytes(original_log)
        run = Mock(side_effect=['active', 'fixture launch', RuntimeError('mapping unavailable'),
                                '', '', '', '[]'])
        env.update(return_address=restore, sys=types.SimpleNamespace(stderr=stderr),
                   run=run, require_idle_workload=Mock(), log_json=Mock(),
                   host_addrs=Mock(side_effect=[[], [address], [address]]),
                   args=types.SimpleNamespace(launch_token='fixture-token'),
                   addr='192.0.2.1/24', h={'ipv4': address['local']}, dev='fixture-nic',
                   boot='fixture-boot', unit=self.starter.UNIT, launch_description='fixture launch',
                   state_dir=self.root, out=out, transferred=True,
                   failure=RuntimeError('stock refused startup'))
        module = ast.fix_missing_locations(ast.Module(body=[attempt], type_ignores=[]))
        with self.assertRaisesRegex(RuntimeError, '^stock refused startup$'):
            exec(compile(module, '<failed start>', 'exec'), env)
        restore.assert_called_once_with()
        stderr.write.assert_called_once()
        run.assert_any_call('systemctl', 'stop', self.starter.UNIT)
        run.assert_any_call('ip', '-4', 'addr', 'add', '192.0.2.1/24', 'dev', 'fixture-nic')
        self.starter.log_json.assert_any_call('final-mapping-error', dict(
            pid=None, error="RuntimeError('mapping unavailable')", boot='fixture-boot'))
        self.assertEqual(out.read_bytes(), original_log)

    def test_scheduler_thread_policies_and_phase_evidence(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                self.setup_arm(mode)
                sysinfo = self.proc / 'sys/kernel/random'
                sysinfo.mkdir(parents=True)
                (sysinfo / 'boot_id').write_text(self.host.BOOT + '\n')
                modules = self.root / 'modules'
                (modules / 'ksched').mkdir(parents=True)
                self.host.output = Mock(return_value={'exit': 0, 'output': '[{"ifname":"fixture"}]'})
                phase = self.host.host_phase('junction', {str(self.image): self.host.CANDIDATE_SHA},
                                            self.root, self.proc, modules)
                valid = self.worker.scheduler(self.host, phase)
                self.assertEqual(valid['threads']['10']['cpus'], [3])
                self.assertEqual(valid['app_cpus'], [4])
                self.assertEqual(valid['cgroup']['effective_cpus'], [3, 4])
                self.assertEqual(valid['cgroup']['path'], UNIT_GROUP)
                self.assertEqual(valid['siblings'], {'3': [3, 131], '4': [4, 132]})
                self.assertEqual(self.record.scheduler_sample(self.scheduler, self.image)['cgroup'], valid['cgroup'])

                helper = self.scheduler / 'task/11'
                self.affinities[11] = {3, 4}
                (helper / 'stat').write_text(task_stat(11, 4, 101))
                if mode == 'stockmask':
                    witness = self.scheduler_sample()
                    self.assertEqual(witness['threads']['11']['cpu'], 4)
                    self.assertEqual(witness['threads']['11']['cpus'], [3, 4])
                    self.affinities[11] = {4}
                    self.assertEqual(self.scheduler_sample()['threads']['11']['cpus'], [4])
                else:
                    with self.assertRaisesRegex(ValueError, 'IAS task 11'):
                        self.scheduler_sample()

                for affinity in (set(), {2}, {3, 5}):
                    self.affinities[11] = affinity
                    with self.assertRaisesRegex(ValueError, 'IAS task 11'):
                        self.scheduler_sample()
                self.affinities[11] = {3}
                (helper / 'stat').write_text(task_stat(11, 3, 101))
                self.policies[11] = 1
                with self.assertRaisesRegex(ValueError, 'SCHED_OTHER'):
                    self.scheduler_sample()
                self.policies[11] = 0
                (helper / 'stat').write_text(task_stat(11, 2, 101))
                with self.assertRaisesRegex(ValueError, 'IAS task 11'):
                    self.scheduler_sample()
                (helper / 'stat').write_text(task_stat(11, 3, 101))
                self.affinities[10] = {3, 4}
                with self.assertRaisesRegex(ValueError, 'IAS task 10'):
                    self.scheduler_sample()
                self.affinities[10] = {3}
                (helper / 'stat').write_text(task_stat(11, 3, 889))
                with self.assertRaisesRegex(ValueError, 'identity drift'):
                    self.host.scheduler_sample(self.scheduler, self.image, previous=valid)
                argv = self.host.scheduler_argv(self.image)
                argv[-3] = '3,4' if mode == 'stockmask' else '2,3,4'
                (self.scheduler / 'cmdline').write_bytes(os.fsencode('\0'.join(argv)) + b'\0')
                with self.assertRaisesRegex(ValueError, 'wrong IAS argv'):
                    self.scheduler_sample()

    def test_group_exactness_and_topology(self):
        self.setup_arm('twocore')
        for bad in ['/system.slice', UNIT_GROUP + '.extra', UNIT_GROUP + '/child',
                    '/system.slice/./' + UNIT_GROUP.split('/')[-1],
                    UNIT_GROUP + '\n0::' + UNIT_GROUP, UNIT_GROUP + ' (deleted)']:
            self.member(self.scheduler, bad)
            with self.subTest(path=bad), self.assertRaisesRegex(ValueError, 'exact unified cgroup'):
                self.scheduler_sample()
        self.member(self.scheduler)
        self.member(self.scheduler / 'task/11', '/system.slice')
        with self.assertRaisesRegex(ValueError, 'exact unified cgroup'):
            self.scheduler_sample()
        self.member(self.scheduler / 'task/11')
        for cpus in ['2-4', '3', '4', '3,4,5', '', '4-3', '3,,4']:
            self.effective.write_text(cpus + '\n')
            with self.subTest(effective=cpus), self.assertRaises(ValueError):
                self.scheduler_sample()
        self.effective.write_text('3,4\n')
        self.assertEqual(self.scheduler_sample()['cgroup']['effective_cpus'], [3, 4])
        self.effective.unlink()
        self.effective.symlink_to(self.procs_file)
        with self.assertRaisesRegex(ValueError, 'invalid effective cpuset path'):
            self.scheduler_sample()
        self.effective.unlink()
        self.effective.write_text('3-4\n')
        sibling = self.cpu / 'cpu4/topology/thread_siblings_list'
        for bad in ['3-4', '4,131', '132']:
            sibling.write_text(bad + '\n')
            with self.subTest(siblings=bad), self.assertRaisesRegex(ValueError, 'distinct physical cores'):
                self.scheduler_sample()

    def mock_join(self, *, move=True, effective=None):
        def write(fd, data):
            self.assertTrue(stat.S_ISREG(os.fstat(fd).st_mode))
            self.assertEqual(os.fstat(fd).st_ino, self.procs_file.stat().st_ino)
            self.assertEqual(data, b'20\n')
            size = os.write(fd, data)
            if move:
                self.member(self.guest)
            if effective is not None:
                self.effective.write_text(effective + '\n')
            return size
        self.host_os.write = Mock(side_effect=write)
        self.member(self.guest, '/user.slice')

    def test_preexec_join_and_guest_samples(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                self.setup_arm(mode)
                admission = self.scheduler_sample()
                self.mock_join()
                self.host.join_guest_cgroup(admission)
                self.host_os.write.assert_called_once()
                self.host_os.sched_setaffinity.assert_called_once_with(0, {4})
                self.assertEqual(self.procs_file.read_bytes(), b'20\n')
                witness = self.host.app_sample(self.guest, admission['cgroup'])
                self.assertEqual(witness['cgroup'], admission['cgroup'])
                self.assertEqual(witness['cpus'], [4])
                self.assertEqual(witness['threads']['21']['cpu'], 4)
                self.member(self.guest / 'task/21', '/user.slice')
                with self.assertRaisesRegex(ValueError, 'exact unified cgroup'):
                    self.host.app_sample(self.guest, admission['cgroup'])
                self.member(self.guest / 'task/21')
                self.affinities[21] = {3, 4}
                with self.assertRaisesRegex(ValueError, 'expected app CPU 4'):
                    self.host.app_sample(self.guest, admission['cgroup'])

    def setup_foreground(self, mode):
        self.setup_arm(mode)
        host, followup = self.host, self.root / 'followup'
        instance = 'foreground-fixture'
        folder = followup / 'services' / instance
        (followup / f'foreground-{mode}.config').write_text(
            'host_addr 10.10.1.1\nhost_netmask 255.255.255.0\nhost_gateway 10.10.1.2\n'
            'runtime_kthreads 1\nruntime_spinning_kthreads 0\nruntime_guaranteed_kthreads 1\n'
            'runtime_priority lc\nruntime_quantum_us 0\nruntime_qdelay_us 50\n'
            'enable_directpath qs\n')
        boot = self.proc / 'sys/kernel/random/boot_id'
        boot.parent.mkdir(parents=True)
        boot.write_text(host.BOOT + '\n')
        self.host_os.fsencode = os.fsencode
        self.host_os.geteuid = lambda: 0
        self.host_os.environ = {}
        host.argparse = Mock()
        parser = host.argparse.ArgumentParser.return_value
        parser.error.side_effect = AssertionError('foreground fixture rejected')
        parser.parse_args.return_value = types.SimpleNamespace(
            stack='junction', instance=instance, port=42000, seconds=10, cpu=4,
            threads=1, control_port=42, launch_token=None)
        host.signal = types.SimpleNamespace(signal=Mock(), SIGTERM=15, SIGHUP=1, SIGINT=2)
        host.pwd = types.SimpleNamespace(getpwnam=lambda _: types.SimpleNamespace(
            pw_uid=1000, pw_gid=1000))
        runtime = self.root / host.RUNTIME
        (self.guest / 'exe').symlink_to(runtime)
        (self.guest / 'maps').write_text(
            f'{host.GUEST_START:x}-{host.GUEST_END:x} ---p 00000000 00:00 0\n')
        digest = 'f1' * 32
        manifest = {str(path): digest for path in (followup / host.MEMCACHED, runtime,
                                                  followup / 'libevent.so')}
        host.shared_manifest = Mock(return_value=(manifest, []))
        host.file_identity = Mock(return_value=dict(sha256=digest))
        host.check_exe = Mock(return_value=dict(path=str(runtime)))
        host.host_phase = Mock(return_value={'iokernel': {'pid': 10,
                                                          'placement': self.scheduler_sample()}})
        host.machine = Mock(return_value={})
        host.process = lambda pid, maps: dict(maps=maps, sched='')
        child = types.SimpleNamespace(pid=20, returncode=None)
        host.subprocess = types.SimpleNamespace(Popen=Mock(return_value=child),
                                               STDOUT=subprocess.STDOUT)
        host.child_exited = Mock(return_value=False)
        host.terminate = Mock(side_effect=lambda proc: setattr(proc, 'returncode', -15))
        return folder, child

    def test_foreground_mapping_retry_and_terminal_placement(self):
        for mode in MODES:
            for violation in (None, 'guest', 'scheduler'):
                with self.subTest(mode=mode, violation=violation):
                    folder, child = self.setup_foreground(mode)
                    host = self.host
                    ready = folder / 'verified-server.json'
                    bad_task = {
                        'guest': (self.guest / 'task/21/stat', task_stat(21, 3, 201),
                                  'invalid guest task placement'),
                        'scheduler': (self.scheduler / 'task/11/stat', task_stat(11, 2, 101),
                                       'IAS task 11'),
                    }.get(violation)
                    clock = 0

                    def verify_maps(*args, **kwargs):
                        if host.verify_maps.call_count == 1:
                            raise ValueError('fixture runtime mappings incomplete')
                        if bad_task and host.verify_maps.call_count == 2:
                            path, stat_row, _ = bad_task
                            path.write_text(stat_row)
                        return {}

                    def sleep(_):
                        nonlocal clock
                        clock += 1
                        # The next tick would see valid placement again.
                        if bad_task:
                            bad_task[0].write_text(valid_stat)
                        if ready.exists():
                            (folder / 'STOP').touch()

                    valid_stat = bad_task[0].read_text() if bad_task else None
                    host.verify_maps = Mock(side_effect=verify_maps)
                    host.time = types.SimpleNamespace(
                        time=lambda: host.LAUNCH_AT - 120, monotonic=lambda: clock,
                        time_ns=lambda: 1, sleep=sleep)
                    if bad_task:
                        with self.assertRaisesRegex(ValueError, bad_task[2]):
                            host.main()
                    else:
                        host.main()
                    stop = json.loads((folder / 'stop.json').read_text())
                    host.terminate.assert_called_once_with(child)
                    self.assertEqual(host.verify_maps.call_count, 2)
                    self.assertEqual(ready.exists(), bad_task is None)
                    self.assertEqual(stop['verified'], bad_task is None)
                    if bad_task:
                        self.assertIn(bad_task[2], stop['error'])
                    else:
                        self.assertIsNone(stop['error'])

    def test_worker_placement_exit_race_and_violations(self):
        for change, result, detail in [
            ('zombie', 'child_exit', 'proc_stat'),
            ('helper zombie at exit', 'child_exit', 'waitid'),
            ('helper zombie alone', 'live_verification_failed', 'task state'),
            ('affinity change', 'live_verification_failed', 'expected app CPU 4'),
            ('cgroup change', 'live_verification_failed', 'exact unified cgroup'),
        ]:
            with self.subTest(change=change):
                self.setup_arm('twocore')
                child = types.SimpleNamespace(pid=20)
                worker, host, proc = self.worker, self.host, self.guest
                parent = os.getpid()
                (proc / 'stat').write_text(task_stat(20, 4, 200, parent=parent, session=20))
                argv = ['/fixture/junction_run', 'runtime.config']
                (proc / 'cmdline').write_bytes(os.fsencode('\0'.join(argv) + '\0'))
                (proc / 'status').write_text('Uid:\t1000 1000 1000 1000\nGid:\t1000 1000 1000 1000\n')
                (proc / 'maps').write_text('fixture runtime mappings\n')
                runtime = dict(path=argv[0], sha256='fixture', device=[0, 1], inode=2)
                receipt = dict(launch_host_ns=100, launch_wall=0, seconds=2,
                               first_verified_ready_host_ns=101, child={'start_ticks': 200},
                               argv=argv, software={'files': {'runtime': runtime}},
                               scheduler=self.scheduler_sample())
                worker.monotonic = lambda: 102
                worker.time = types.SimpleNamespace(time=lambda: 0)
                worker.drain = Mock()
                worker.registration = Mock(return_value=['registered'] * 4)
                worker.verify_maps = Mock(return_value={})
                host.STOP_AT = 120
                host.check_exe = Mock(return_value=runtime)
                # A later exit leaves an observed placement violation intact.
                waitid = Mock(side_effect=[None, None if change == 'helper zombie alone' else object()])
                self.host_os.waitid = waitid
                self.host_os.P_PID = 1
                self.host_os.WEXITED, self.host_os.WNOHANG, self.host_os.WNOWAIT = 2, 4, 8
                sample = host.app_sample

                def change_during_sample(proc, group):
                    if change == 'zombie':
                        (proc / 'stat').write_text(task_stat(20, 4, 200, 'Z', parent=parent, session=20))
                    elif change.startswith('helper zombie'):
                        (proc / 'task/21/stat').write_text(task_stat(21, 4, 201, 'Z'))
                    elif change == 'affinity change':
                        self.affinities[21] = {3, 4}
                    else:
                        self.member(proc / 'task/21', '/user.slice')
                    return sample(proc, group)

                host.app_sample = Mock(side_effect=change_during_sample)
                self.assertEqual(worker.monitor(host, child, self.root, types.SimpleNamespace(pw_uid=1000),
                                                None, bytearray(), io.StringIO(), receipt, lambda: None), result)
                host.app_sample.assert_called_once_with(proc, receipt['scheduler']['cgroup'])
                if result == 'child_exit':
                    self.assertEqual(receipt['exit_observation'], detail)
                    self.assertNotIn('error', receipt)
                else:
                    self.assertIn(detail, receipt['error'])
                    self.assertNotIn('exit_observation', receipt)
                expected_waits = 2 if change.startswith('helper zombie') else 1
                self.assertEqual(waitid.call_count, expected_waits)
                waitid.assert_called_with(1, child.pid, 2 | 4 | 8)

    def test_preexec_refuses_bad_group_before_or_after_write(self):
        for case in ('wrong effective', 'did not move', 'mask changed', 'scheduler gone',
                     'wrong cgroup inode', 'symlink writer'):
            with self.subTest(case=case):
                self.setup_arm('twocore')
                admission = self.scheduler_sample()
                self.mock_join(move=case != 'did not move',
                               effective='4' if case == 'mask changed' else None)
                if case == 'wrong effective':
                    self.effective.write_text('2-4\n')
                elif case == 'scheduler gone':
                    (self.scheduler / 'stat').write_text(task_stat(10, 3, 500))
                elif case == 'wrong cgroup inode':
                    admission['cgroup'] = dict(admission['cgroup'], inode=-1)
                elif case == 'symlink writer':
                    foreign = self.root / 'foreign.procs'
                    foreign.touch()
                    self.procs_file.unlink()
                    self.procs_file.symlink_to(foreign)
                error = OSError if case == 'symlink writer' else ValueError
                with self.assertRaises(error):
                    self.host.join_guest_cgroup(admission)
                self.assertEqual(self.host_os.write.call_count,
                                 int(case in ('did not move', 'mask changed')))

    def test_both_guest_popen_callbacks_are_child_only(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                self.setup_arm(mode)
                for filename, env in [
                    (f'host_{mode}.py', {'join_guest_cgroup': Mock(), 'scheduler': object(),
                                         'cmd': ['/original/junction_run', 'config'], 'env': {}, 'log': None}),
                    (f'guest_file_{mode}_1.py', {'host': types.SimpleNamespace(ROOT=self.root, join_guest_cgroup=Mock()),
                                                 'receipt': {'argv': ['/original/junction_run', 'runtime.config'],
                                                             'env': {}, 'scheduler': object()},
                                                 'writer': None}),
                ]:
                    with self.subTest(entry=filename):
                        ast_tree = ast.parse(self.files[filename])
                        calls = [node for node in ast.walk(ast_tree) if isinstance(node, ast.Call)
                                 and isinstance(node.func, ast.Attribute) and node.func.attr == 'Popen']
                        self.assertEqual(len(calls), 1)
                        captured = Mock()
                        env = dict(env, subprocess=types.SimpleNamespace(
                            Popen=captured, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT))
                        eval(compile(ast.Expression(calls[0]), '<Popen>', 'eval'), env)
                        child_call = captured.call_args
                        join = env['join_guest_cgroup'] if 'scheduler' in env else env['host'].join_guest_cgroup
                        admission = env['scheduler'] if 'scheduler' in env else env['receipt']['scheduler']
                        expected_argv = env['cmd'] if 'cmd' in env else env['receipt']['argv']
                        join.assert_not_called()
                        self.assertIs(child_call.args[0], expected_argv)
                        self.assertTrue(child_call.kwargs['start_new_session'])
                        child_call.kwargs['preexec_fn']()
                        join.assert_called_once_with(admission)


if __name__ == '__main__':
    unittest.main()

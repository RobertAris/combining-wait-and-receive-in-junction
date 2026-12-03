#!/usr/bin/env python3
"""Offline fixtures for the tenant actor. All launches and signals are mocked."""

from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
import tenant_actor as actor

GOOD_LOG = (b'[  0.000101] CPU 04| <5> cfg: provisioned 1 cores (0 guaranteed, 1 burstable, 0 spinning)\n'
            b'[  0.000102] CPU 04| <5> cfg: task is best effort (BE)\n'
            b'[  0.000103] CPU 04| <5> addr:       10.10.1.4\n'
            b'[  0.155963] CPU 04| <5> started control server on port 47\n'
            b'memcached 1.6.24\n')
USER = SimpleNamespace(pw_uid=1234, pw_gid=2345)
SCHED_SHA = 'b' * 64


class Clock:
    def __init__(self):
        self.ns = actor.NSEC

    def monotonic_ns(self):
        return self.ns

    def sleep(self, seconds):
        self.ns += max(1, round(seconds * actor.NSEC))


def process(pid, parent, cpu):
    return dict(pid=pid, ppid=parent, start_ticks=1000 + pid, pgrp=pid, session=pid, cpu=cpu,
                state='S', user_ticks=0, system_ticks=0)


def inputs(args, timestamp):
    return dict(host_ns=timestamp, worker=process(420, 410, 4), cpus=[4],
                scheduler=process(args.pid, 1, 3))


class OfflineActor(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.clock = Clock()
        self.patch('ROOT', self.root)
        self.patch('PROC', self.root / 'proc')
        self.patch('CGROUP', self.root / 'sys/fs/cgroup')
        self.stack.enter_context(patch.object(actor.time, 'monotonic_ns', self.clock.monotonic_ns))
        self.stack.enter_context(patch.object(actor.time, 'sleep', self.clock.sleep))
        self.stack.enter_context(patch.object(actor.time, 'time', lambda: actor.LAUNCH_AT - 100))
        self.spawn = self.stack.enter_context(patch.object(actor.subprocess, 'Popen'))
        self.system = self.patch('system_output', side_effect=AssertionError('live command'))
        self.kill = self.stack.enter_context(patch.object(actor.os, 'killpg'))
        self.waitid = self.stack.enter_context(patch.object(actor.os, 'waitid', create=True))
        self.args = self.arguments('pulse')
        self.stopped = lambda: None

    def patch(self, name, *args, **kwargs):
        return self.stack.enter_context(patch.object(actor, name, *args, **kwargs))

    @staticmethod
    def arguments(action, mode='hw50'):
        return actor.arguments([action, 'jf-chp-fixture', mode, '405', '1405', SCHED_SHA])

    def worker_file(self):
        folder = self.root / 'followup/ias' / self.args.case
        folder.mkdir(parents=True)
        return folder / 'samples.jsonl'

    def test_first_flushed_row(self):
        file = self.worker_file()
        first = json.dumps(inputs(self.args, self.clock.ns)).encode() + b'\n'
        file.write_bytes(first[:19])

        def flush(seconds):
            self.clock.sleep(seconds)
            with file.open('ab') as stream:
                stream.write(first[19:] + b'{"host_ns":99999999999999}\n')

        with patch.object(actor.time, 'sleep', flush):
            source = actor.wait_first(self.args, self.clock.ns, self.stopped)
        self.assertEqual(source['line'].encode(), first)
        self.assertEqual(source['sha256'], hashlib.sha256(first).hexdigest())
        self.assertEqual(source['row']['worker']['pid'], 420)

    def test_stale_future_and_wrong_worker_sample_fail(self):
        now = self.clock.ns
        for timestamp in (now - 1, now + 1):
            with self.subTest(timestamp=timestamp):
                with self.assertRaisesRegex(ValueError, 'stale or shifted'):
                    actor.validate_row(inputs(self.args, timestamp), now, now, self.args)
        row = inputs(self.args, now)
        row['worker']['pgrp'] = 421
        with self.assertRaisesRegex(ValueError, 'owned child session'):
            actor.validate_row(row, now, now, self.args)
        row = inputs(self.args, now)
        row['scheduler']['start_ticks'] -= 1
        with self.assertRaisesRegex(ValueError, 'wrong scheduler'):
            actor.validate_row(row, now, now, self.args)

    def test_first_partial_row_times_out(self):
        file = self.worker_file()
        file.write_bytes(b'{"host_ns":')
        self.patch('READY_WAIT', 30_000_000)
        with self.assertRaisesRegex(ValueError, 'first flushed'):
            actor.wait_first(self.args, self.clock.ns, self.stopped)

    def test_replaced_sample_fails(self):
        file = self.worker_file()
        file.write_bytes(b'{"host_ns":')
        replacement = file.with_name('replacement')
        replacement.write_bytes(json.dumps(inputs(self.args, self.clock.ns)).encode() + b'\n')

        def replace(seconds):
            self.clock.sleep(seconds)
            replacement.replace(file)

        with patch.object(actor.time, 'sleep', replace):
            with self.assertRaisesRegex(ValueError, 'sample file was replaced'):
                actor.wait_first(self.args, self.clock.ns, self.stopped)

    def test_wrong_boot_or_unit(self):
        boot = actor.PROC / 'sys/kernel/random/boot_id'
        boot.parent.mkdir(parents=True)
        boot.write_text('other-boot\n')
        with self.assertRaisesRegex(ValueError, 'wrong server boot'):
            actor.boot()
        supervisor = process(500, 1, 0)
        with patch.object(actor, 'proc_group', return_value='/system.slice/other.service'):
            with self.assertRaisesRegex(ValueError, 'wrong actor systemd unit'):
                actor.unit_identity(self.args, supervisor)
        unit = f'junction-churn-{self.args.case}-pulse.service'
        group = f'/system.slice/{unit}'
        directory = actor.CGROUP / group.lstrip('/')
        directory.mkdir(parents=True)
        (directory / 'cpuset.cpus.effective').write_text('0,2,4\n')
        self.system.side_effect = None
        props = dict(Id=unit, ControlGroup=group, LoadState='loaded', ActiveState='active',
                     MainPID=500, Type='exec', Restart='no',
                     KillMode='control-group', SendSIGKILL='yes',
                     RuntimeMaxUSec='30s', TimeoutStopUSec='2s')
        with patch.object(actor, 'proc_group', return_value=group):
            self.system.return_value = ''.join(f'{k}={v}\n' for k, v in props.items()).encode()
            self.assertEqual(actor.unit_identity(self.args, supervisor)['name'], unit)
            props['RuntimeMaxUSec'] = 'infinity'
            self.system.return_value = ''.join(f'{k}={v}\n' for k, v in props.items()).encode()
            with self.assertRaisesRegex(ValueError, 'unbounded'):
                actor.unit_identity(self.args, supervisor)

    def test_scheduler_identity_and_modes(self):
        proc = actor.PROC / str(self.args.pid)
        for tid in (405, 406):
            (proc / 'task' / str(tid)).mkdir(parents=True)
        for mode in ('hw50', 'shared'):
            with self.subTest(mode=mode):
                args = self.arguments('pulse', mode)
                expected = {'path': str(actor.scheduler_path(args)), 'sha256': args.sha}
                argv = [expected['path'], *actor.IAS_ARGS]
                env = ['CALADAN_SHARE_CONTROL=1'] if mode == 'shared' else []
                (proc / 'cmdline').write_bytes(b'\0'.join(word.encode() for word in argv) + b'\0')
                (proc / 'environ').write_bytes(b'\0'.join(word.encode() for word in env) + b'\0')
                with (patch.object(actor, 'placement', side_effect=lambda p, c: process(int(p.name), 1, c)),
                      patch.object(actor, 'proc_stat', return_value=process(405, 1, 3)),
                      patch.object(actor, 'verify_exe')):
                    info = actor.scheduler(args, expected)
                    self.assertEqual(info['threads']['406']['cpu'], 3 if mode == 'shared' else 2)
                    args.ticks -= 1
                    with self.assertRaisesRegex(ValueError, 'start ticks'):
                        actor.scheduler(args, expected)
                    args.ticks += 1
                    (proc / 'cmdline').write_bytes(b'wrong-policy\0')
                    with self.assertRaisesRegex(ValueError, 'scheduler argv'):
                        actor.scheduler(args, expected)

    def test_staged_manifest_elf_and_overlay(self):
        content = b'\x7fELF\x02\x01' + b'\x00' * 58 + b'fixture ELF'
        sha = hashlib.sha256(content).hexdigest()
        args = self.arguments('pulse', 'shared')
        args.sha = sha
        paths = [self.root / actor.RUNTIME, self.root / actor.MEMCACHED,
                 self.root / actor.STOCK_IO, actor.scheduler_path(args)]
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        primary = {str(path): sha for path in paths[:-1]}
        (self.root / 'followup/software.json').write_text(json.dumps(primary))
        overlay = self.root / 'followup/share-software.json'
        overlay.write_text(json.dumps({**primary, str(paths[-1]): sha}))
        software = actor.load_software(args)
        self.assertEqual(software['files']['runtime']['header_sha256'],
                         hashlib.sha256(content[:64]).hexdigest())
        self.assertEqual(len(software['manifests']), 2)
        overlay.write_text(json.dumps(primary))
        with self.assertRaisesRegex(ValueError, 'overlay'):
            actor.load_software(args)

    def install_launch(self, *, log=GOOD_LOG, normal=True, setup_delay=0, interrupt=False):
        tracker = dict(count=0, active=None)
        child_info = process(520, os.getpid(), 4)
        self.patch('owned_child', return_value=child_info)
        self.patch('observe_runtime', side_effect=lambda child, slot, *args: slot['child'].update(first_runtime=child_info, last_runtime=child_info))
        self.patch('unit_members', side_effect=lambda unit: {os.getpid()} |
                   ({520} if tracker['active'] is not None else set()))

        def popen(argv, **kwargs):
            self.assertIsNone(tracker['active'])
            self.assertEqual(argv[:4], ['taskset', '-c', '4', str(self.root / actor.RUNTIME)])
            self.assertEqual(argv[-3:], ['--', str(self.root / actor.MEMCACHED), '-V'])
            self.assertTrue(kwargs['start_new_session'])
            self.assertEqual(kwargs['env']['DROP_PRIV_UID'], str(USER.pw_uid))
            reader, writer = os.pipe()
            os.write(writer, log)
            os.close(writer)
            self.clock.sleep(setup_delay)
            tracker['count'] += 1
            tracker['active'] = self.clock.ns

            def wait(timeout):
                self.assertEqual(timeout, 1)
                tracker['active'] = None
                return 0 if normal else -signal.SIGKILL

            return SimpleNamespace(pid=520, wait=wait, stdout=os.fdopen(reader, 'rb'))

        self.spawn.side_effect = popen
        self.waitid.side_effect = lambda *args: (object() if normal and tracker['active'] is not None
                                                 and self.clock.ns - tracker['active'] >= 20_000_000 else None)
        if interrupt:
            self.stopped = lambda: signal.SIGHUP if tracker['active'] is not None else None
        return tracker

    def install_run(self, args, *, ready=True):
        folder = self.root / 'followup/churn' / args.case / args.action
        folder.mkdir(parents=True)
        sample = inputs(args, self.clock.ns + 250_000_000)

        @contextmanager
        def output(_args):
            yield folder, folder

        self.patch('output_directory', output)
        self.patch('boot', return_value=actor.BOOT)
        self.patch('placement', return_value=process(os.getpid(), 1, 0))
        self.patch('proc_words', return_value=['python3', 'tenant_actor.py', args.action])
        self.patch('unit_identity', return_value=dict(lineage=[process(os.getpid(), 1, 0)]))
        self.patch('check_supervisor')
        self.patch('scheduler', return_value=dict(sample['scheduler'], app_cpus=[4]))
        self.patch('load_software', return_value=dict(files={'runtime': {}, 'scheduler': {}},
                                                     manifests=[]))
        self.patch('host_phase', return_value={})
        self.patch('check_phase')
        self.patch('check_port')
        self.patch('worker_live')
        self.stack.enter_context(patch.object(actor.os, 'geteuid', return_value=0))
        self.stack.enter_context(patch.object(actor.pwd, 'getpwnam', return_value=USER))
        if ready:
            self.patch('wait_first', return_value=dict(row=sample))
        return folder, sample

    def test_six_serial_admissions(self):
        folder, sample = self.install_run(self.args)
        tracker = self.install_launch()
        receipt = actor.run(self.args, self.stopped)
        self.assertTrue(receipt['ok'], receipt['error'])
        self.assertEqual(tracker['count'], 6)
        self.assertIsNone(tracker['active'])
        self.kill.assert_not_called()
        for number, slot in enumerate(receipt['slots'], 1):
            self.assertEqual(slot['intended_host_ns'], sample['host_ns'] + number * actor.NSEC)
            self.assertEqual(slot['dispatch_host_ns'], slot['intended_host_ns'])
            self.assertLessEqual(slot['finished_host_ns'], slot['deadline_host_ns'])
            self.assertEqual(slot['version_line'], 'memcached 1.6.24')
            self.assertEqual(slot['child']['bootstrap_cpu'], 4)
            self.assertTrue(slot['child']['unit_clean'])
            self.assertEqual(slot['log']['sha256'], hashlib.sha256(GOOD_LOG).hexdigest())
            self.assertEqual((folder / f'slot-{number}.log').read_bytes(), GOOD_LOG)
        self.assertEqual(json.loads((folder / 'actor.json').read_bytes()), receipt)

    def test_quiet_matches_timing_without_child(self):
        args = self.arguments('quiet')
        folder, sample = self.install_run(args)
        receipt = actor.run(args, self.stopped)
        self.assertTrue(receipt['ok'], receipt['error'])
        self.spawn.assert_not_called()
        self.kill.assert_not_called()
        self.assertEqual(list(folder.glob('slot-*.log')), [])
        for number, slot in enumerate(receipt['slots'], 1):
            self.assertEqual(slot['dispatch_host_ns'], sample['host_ns'] + number * actor.NSEC)
            self.assertIsNone(slot['child'])
            self.assertIsNone(slot['exit_host_ns'])

    def test_timeout_cleanup_preserves_raw_log(self):
        folder, _ = self.install_run(self.args)
        tracker = self.install_launch(normal=False)
        receipt = actor.run(self.args, self.stopped)
        slot = receipt['slots'][0]
        self.assertFalse(receipt['ok'])
        self.assertTrue(slot['timed_out'])
        self.assertEqual(slot['returncode'], -signal.SIGKILL)
        self.assertIsNone(tracker['active'])
        self.assertEqual([call.args for call in self.kill.call_args_list],
                         [(520, signal.SIGTERM), (520, signal.SIGKILL)])
        self.assertEqual((folder / 'slot-1.log').read_bytes(), GOOD_LOG)
        self.assertFalse(receipt['slots'][1]['ok'])
        self.assertEqual(json.loads((folder / 'actor.json').read_bytes()), receipt)

    def test_cleanup_refuses_wrong_process_group(self):
        child = SimpleNamespace(pid=520)
        slot = actor.slot_record(1)
        info = process(child.pid, os.getpid(), 4)
        slot['child'] = dict(at_spawn=info)
        unit = dict(lineage=[process(os.getpid(), 1, 0)])
        with patch.object(actor, 'proc_stat', return_value=dict(info, pgrp=521)):
            with self.assertRaisesRegex(ValueError, 'outside the owned session'):
                actor.clean_child(child, slot, unit)
        self.kill.assert_not_called()

    def test_interruption_cleans_own_group(self):
        self.install_run(self.args)
        tracker = self.install_launch(normal=False, interrupt=True)
        # Capture the signal independently of the child's subsequent cleanup.
        stopped = self.stopped
        caught = None

        def latched():
            nonlocal caught
            caught = caught or stopped()
            return caught

        receipt = actor.run(self.args, latched)
        self.assertFalse(receipt['ok'])
        self.assertEqual(receipt['signal'], signal.SIGHUP)
        self.assertIsNone(tracker['active'])
        self.assertEqual([call.args[0] for call in self.kill.call_args_list], [520, 520])

    def test_dispatch_delay_counts_against_original_slot(self):
        self.install_run(self.args)
        self.install_launch(setup_delay=.751)
        receipt = actor.run(self.args, self.stopped)
        slot = receipt['slots'][0]
        self.assertFalse(receipt['ok'])
        self.assertTrue(slot['timed_out'])
        self.assertGreater(slot['popen_return_host_ns'], slot['deadline_host_ns'])
        self.assertEqual(self.spawn.call_count, 1)

    def test_bootstrap_on_uncounted_cpu_fails(self):
        self.install_run(self.args)
        self.install_launch(log=GOOD_LOG.replace(b'CPU 04', b'CPU 00', 3))
        receipt = actor.run(self.args, self.stopped)
        self.assertFalse(receipt['ok'])
        self.assertIn('pre-registration', receipt['error'])

    def test_missing_verified_exec_fails(self):
        self.install_run(self.args)
        self.install_launch()
        self.patch('observe_runtime', return_value=None)
        receipt = actor.run(self.args, self.stopped)
        self.assertFalse(receipt['ok'])
        self.assertIn('before executable identity', receipt['error'])

    def test_exe_disappears_only_during_verified_exit(self):
        child=SimpleNamespace(pid=520)
        info=process(520, os.getpid(), 4)
        self.patch('owned_child',return_value=info)
        slot={'child':{'at_spawn':info,'first_runtime':info}, 'deadline_host_ns':self.clock.ns+100_000_000}
        with patch.object(actor.os,'readlink',side_effect=FileNotFoundError), patch.object(actor,'child_exited',side_effect=[False,False,True]):
            actor.observe_runtime(child,slot,{}, {'app_cpus':[4]}, {'path':'/runtime'})
        with patch.object(actor.os,'readlink',side_effect=FileNotFoundError), patch.object(actor,'child_exited',return_value=False):
            with self.assertRaises(FileNotFoundError):
                actor.observe_runtime(child,slot,{}, {'app_cpus':[4]}, {'path':'/runtime'})

    def test_unexpected_exec_rejected(self):
        info = process(520, os.getpid(), 4)
        self.patch('owned_child', return_value=info)
        with patch.object(actor.os, 'readlink', return_value='/usr/bin/true'):
            with self.assertRaisesRegex(ValueError, 'unexpected executable'):
                actor.observe_runtime(SimpleNamespace(pid=520), {'child': {'at_spawn': info, 'first_runtime': None}},
                                      {}, {'app_cpus':[4]}, {'path':'/runtime'})

    def test_wrong_application_line_is_retained(self):
        folder, _ = self.install_run(self.args)
        log = GOOD_LOG.replace(b'memcached 1.6.24', b'memcached 1.6.23')
        self.install_launch(log=log)
        receipt = actor.run(self.args, self.stopped)
        self.assertFalse(receipt['ok'])
        self.assertEqual(receipt['slots'][0]['version_line'], 'memcached 1.6.23')
        self.assertEqual((folder / 'slot-1.log').read_bytes(), log)

    def test_occupied_destination_is_immutable(self):
        folder = self.root / 'followup/churn' / self.args.case / self.args.action
        folder.mkdir(parents=True, mode=0o711)
        for path in (folder.parent, folder.parent.parent):
            path.chmod(0o711)
        path = folder / 'actor.json'
        path.write_bytes(b'original\n')
        with self.assertRaises(FileExistsError):
            with actor.output_directory(self.args):
                self.fail('destination was reused')
        self.assertEqual(path.read_bytes(), b'original\n')
        self.spawn.assert_not_called()

    def test_sentinel_requires_matching_finished_input(self):
        args = self.arguments('sentinel')
        sample_file = self.worker_file()
        sample = inputs(args, 10)
        raw = json.dumps(sample).encode() + b'\n'
        sample_file.write_bytes(raw)
        source = dict(folder=str(sample_file.parent), directory_id=actor.input_directory(sample_file.parent),
                      file_id=actor.first_line(sample_file)[1], line=raw.decode(), row=sample)
        folder, _ = self.install_run(args, ready=False)
        tracker = self.install_launch()
        self.patch('input_directory', return_value=source['directory_id'])
        self.patch('first_line', return_value=(raw, source['file_id']))
        worker = dict(id=args.case, ok=True, boot=actor.BOOT, child=sample['worker'],
                      scheduler=sample['scheduler'], first_verified_ready_host_ns=10, exit_host_ns=30)
        (sample_file.parent / 'receipt.json').write_text(json.dumps(worker))
        prior = folder.parent / 'pulse'
        prior.mkdir()
        prior_receipt = dict(action='pulse', case=args.case, mode=args.mode, ok=True, boot=actor.BOOT,
                             software=actor.load_software(args), worker_input=source,
                             scheduler=sample['scheduler'], finished_host_ns=20)
        path = prior / 'actor.json'
        path.write_text(json.dumps(dict(prior_receipt, mode='shared')))
        with self.assertRaisesRegex(ValueError, 'different CASE, phase'):
            actor.sentinel_input(args, folder, dict(software=actor.load_software(args),
                                                  scheduler=sample['scheduler']))
        path.write_text(json.dumps(prior_receipt))
        receipt = actor.run(args, self.stopped)
        self.assertTrue(receipt['ok'], receipt['error'])
        self.assertEqual(tracker['count'], 1)
        self.assertEqual(receipt['slots'][0]['intended_host_ns'], actor.NSEC)
        self.assertEqual(receipt['worker_input'], source)
        self.assertEqual(receipt['preceding_actor']['path'], str(path))


if __name__ == '__main__':
    unittest.main()

"""Offline launch, identity, cleanup and transfer fixtures for the burst runners."""
import base64
import hashlib
import importlib.util
import io
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import client_group
import host_service
import stage

PLACEMENT = {
    'server': dict(boot=host_service.BOOT, root='/fixture/server', ssh='server',
                   ipv4=host_service.IP),
    'client': dict(boot=client_group.BOOT, root='/fixture/client', ssh='client'),
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file(path, contents):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contents)
    return path


def trial_fixture(root):
    source = file(root / 'follow-up/burst/remote_trial.py',
                  Path(__file__).with_name('remote_trial.py').read_bytes())
    placement = root / 'artifacts/extension-2026-12-02/operations/current-placement.json'
    placement.parent.mkdir(parents=True)
    return source, placement


with tempfile.TemporaryDirectory() as tmp:
    source, placement = trial_fixture(Path(tmp))
    placement.write_text(json.dumps(PLACEMENT))
    spec = importlib.util.spec_from_file_location('remote_trial', source)
    remote_trial = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(remote_trial)


def maps_row(path, span='2000-3000', name=None):
    info = path.stat()
    dev = f'{os.major(info.st_dev):x}:{os.minor(info.st_dev):x}'
    return f'{span} r-xp 00000000 {dev} {info.st_ino} {name or path}\n'


class LaunchContract(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_distinct_host_phases_and_exact_iokernel(self):
        proc = self.root / 'proc'
        boot = file(proc / 'sys/kernel/random/boot_id', host_service.BOOT.encode())
        modules = self.root / 'modules'
        modules.mkdir()
        workspace = self.root / 'workspace'
        io_path = file(workspace / host_service.IOKERNEL, b'expected iokernel')
        manifest = {str(io_path): host_service.file_identity(io_path)['sha256']}
        other = file(workspace / 'original/iokerneld', b'old iokernel')

        def proc_exe(pid, path):
            process = proc / str(pid)
            file(process / 'cmdline', os.fsencode(path) + b'\0')
            (process / 'exe').symlink_to(path)
            return process

        # Linux admission is independent of how many foreground Memcached
        # children exist, including within the same workspace.
        elf = file(workspace / 'followup' / host_service.MEMCACHED, b'memcached')
        proc_exe(111, elf)
        proc_exe(222, elf)
        exp = dict(ifname=host_service.NIC, addr_info=[])
        management = dict(ifname='management', addr_info=[])
        address = dict(family='inet', local=host_service.IP)
        exp['addr_info'].append(address)

        def phase(stack):
            result = dict(exit=0, output=json.dumps([exp, management]))
            with patch.object(host_service, 'output', return_value=result):
                return host_service.host_phase(stack, manifest, workspace, proc, modules)

        self.assertIsNone(phase('linux')['iokernel'])
        management['addr_info'].append(address)
        with self.assertRaisesRegex(ValueError, 'wrong Linux phase'):
            phase('linux')
        management['addr_info'].clear()
        for name in ('ksched', 'fake_idle'):
            module = modules / name
            module.mkdir()
            with self.assertRaisesRegex(ValueError, name):
                phase('linux')
            module.rmdir()
        running_io = proc_exe(333, other)
        with self.assertRaisesRegex(ValueError, 'workspace iokernels'):
            phase('linux')
        with self.assertRaisesRegex(ValueError, 'wrong Junction phase'):
            phase('junction')
        exp['addr_info'].clear()
        with self.assertRaisesRegex(ValueError, 'expected'):
            phase('junction')
        (running_io / 'exe').unlink()
        (running_io / 'exe').symlink_to(io_path)
        self.assertEqual(phase('junction')['iokernel']['pid'], 333)
        io_path.write_bytes(b'wrong bytes at correct path')
        with self.assertRaisesRegex(ValueError, 'identity mismatch'):
            phase('junction')

        prior = file(self.root / 'prior-workspace' / host_service.IOKERNEL, b'expected iokernel')
        io_path.unlink()
        io_path.symlink_to(prior)
        file(running_io / 'cmdline', os.fsencode(io_path) + b'\0')
        (running_io / 'exe').unlink()
        (running_io / 'exe').symlink_to(prior)
        with self.assertRaisesRegex(ValueError, 'outside server root'):
            phase('junction')

        boot.write_bytes(b'wrong boot')
        with self.assertRaisesRegex(ValueError, 'wrong server boot'):
            phase('linux')

    def test_maps_verify_live_files_and_renamed_guest_segments(self):
        proc = self.root / 'proc/123'
        mem = file(proc / 'root/guest/renamed-ELF', b'memcached bytes')
        lib = file(proc / 'root/guest/loader patched event', b'libevent bytes')
        runtime = file(self.root / 'junction_run', b'junction bytes')
        (proc / 'exe').symlink_to(runtime)
        exe = host_service.check_exe(proc, runtime, digest(b'junction bytes'))
        lo, hi = 0x4ff000000000, 0x500000000000
        mem_span, lib_span = f'{hi-0x2000:x}-{hi-0x1000:x}', f'{hi-0x1000:x}-{hi:x}'
        heap = f'{lo:x}-{lo+0x1000:x} rw-p 00000000 00:00 0\n'
        reserve = f'{lo+0x1000:x}-{hi-0x2000:x} ---p 00000000 00:00 0\n'
        mem_row = maps_row(mem, mem_span, '/guest/renamed-ELF')
        lib_row = maps_row(lib, lib_span, '/guest/loader patched event')
        prefix = heap + reserve
        maps = prefix + mem_row + lib_row

        def verify(rows, lib_sha=digest(b'libevent bytes')):
            return host_service.verify_maps(proc, rows, exe, digest(b'memcached bytes'),
                                            lib_sha, stack='junction')

        result = verify(maps)
        self.assertEqual(result['memcached']['path'], '/guest/renamed-ELF')
        self.assertEqual(result['libevent']['path'], '/guest/loader patched event')
        with self.assertRaisesRegex(ValueError, 'unsupported.*reservation'):
            verify(mem_row + lib_row)
        with self.assertRaisesRegex(ValueError, 'unsupported.*libevent'):
            verify(prefix + mem_row)
        with self.assertRaisesRegex(ValueError, 'unsupported.*libevent'):
            verify(maps, digest(b'wrong'))
        # A matching runtime copy cannot certify the different file loaded by the guest.
        wrong_lib = file(proc / 'root/guest/other-event', b'different libevent bytes')
        runtime_lib = maps_row(lib, '7f0000000000-7f0000001000', '/guest/loader patched event')
        self.assertEqual(verify(maps + runtime_lib)['libevent']['range'], lib_span)
        with self.assertRaisesRegex(ValueError, 'unsupported.*libevent'):
            verify(prefix + mem_row + maps_row(wrong_lib, lib_span, '/guest/other-event') + runtime_lib)
        runtime_mem = maps_row(mem, '7f0000001000-7f0000002000', '/guest/renamed-ELF')
        with self.assertRaisesRegex(ValueError, 'unsupported.*memcached'):
            verify(prefix + lib_row + runtime_mem)
        # Renaming a replacement over the report path preserves neither its
        # original inode nor acceptable mapping evidence, even for equal bytes.
        replacement = file(lib.with_name('replacement'), b'libevent bytes')
        replacement.replace(lib)
        with self.assertRaisesRegex(ValueError, 'device/inode changed'):
            verify(maps)

    def test_host_publishes_receipt_after_actual_maps(self):
        workspace = self.root / 'workspace'
        base = workspace / 'followup'
        elf = file(base / host_service.MEMCACHED, b'memcached')
        event = file(self.root / 'libs/libevent.so.7', b'event')
        file(base / 'software.json', json.dumps({str(elf): digest(b'memcached'),
                                                 str(event): digest(b'event')}).encode())
        proc = self.root / 'proc'
        file(proc / 'sys/kernel/random/boot_id', host_service.BOOT.encode())
        process = proc / '1234'
        maps = maps_row(elf) + maps_row(event, '3000-4000')
        file(process / 'cmdline', os.fsencode(elf) + b'\0')
        file(process / 'maps', maps.encode())
        (process / 'root').symlink_to('/')
        (process / 'exe').symlink_to(elf)
        modules = self.root / 'modules'
        modules.mkdir()
        address = dict(family='inet', local=host_service.IP)
        interfaces = [dict(ifname=host_service.NIC, addr_info=[address])]
        child = Mock(pid=1234, returncode=0)
        child.poll.return_value = None
        folder = base / 'services/test'

        def stop_after_receipt(_):
            self.assertTrue((folder / 'verified-server.json').is_file())
            (folder / 'STOP').touch()

        signals = {sig: signal.getsignal(sig)
                   for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
        self.addCleanup(lambda: [signal.signal(sig, handler) for sig, handler in signals.items()])
        with (patch.object(host_service, 'ROOT', workspace),
              patch.object(host_service, 'PROC', proc),
              patch.object(host_service, 'MODULES', modules),
              patch.object(host_service, 'LAUNCH_AT', float('inf')),
              patch.object(host_service, 'STOP_AT', float('inf')),
              patch.object(host_service.os, 'geteuid', return_value=0),
              patch.object(host_service.pwd, 'getpwnam', return_value=Mock(pw_uid=123, pw_gid=123)),
              patch.object(host_service, 'machine', return_value={}),
              patch.object(host_service, 'output', return_value=dict(exit=0, output=json.dumps(interfaces))),
              patch.object(host_service.subprocess, 'Popen', return_value=child),
              patch.object(host_service, 'child_exited', return_value=False),
              patch.object(host_service, 'terminate'),
              patch.object(host_service.time, 'sleep', side_effect=stop_after_receipt),
              patch.object(sys, 'argv', ['host_service.py', 'linux', 'test', '42100', '30'])):
            host_service.main()
        receipt = json.loads((folder / 'verified-server.json').read_text())
        self.assertEqual(receipt['pid'], child.pid)
        self.assertEqual(receipt['mapped']['libevent']['sha256'], digest(b'event'))
        self.assertEqual(json.loads((folder / 'process-maps.json').read_text())['maps'], maps)
        self.assertEqual(json.loads((folder / 'stop.json').read_text())['reason'], 'requested')

    def test_controller_stage_fifo(self):
        (self.root / 'original-physical-finished.json').touch()
        fifo = self.root / 'current-placement.json'
        os.mkfifo(fifo)
        with (patch.object(stage, 'ops', self.root), patch.object(stage, 'LAUNCH_AT', float('inf')),
              self.assertRaisesRegex(ValueError, 'regular source')):
            stage.main()

    def test_stage_boot_and_immutable_artifacts(self):
        ns = {'__name__': 'fixture'}
        exec(stage.prepare, ns)
        stage_root = self.root / 'followup'
        boot = file(self.root / 'boot', b'wrong')
        bundle = {name: base64.b64encode(name.encode()).decode()
                  for name in stage.SOURCES['client']}

        def compile_fake(cmd, cwd=None):
            out = cmd[cmd.index('-o') + 1]
            file(cwd / out, (cwd / (out + '.c')).read_bytes())

        ns['run'] = compile_fake

        def prepare():
            with patch.object(sys, 'stdin', io.StringIO(json.dumps(bundle))), io.StringIO() as out:
                with patch.object(sys, 'stdout', out):
                    ns['prepare_stage'](stage_root, 'client', 'expected', float('inf'), boot)

        with self.assertRaisesRegex(ValueError, 'wrong client boot'):
            prepare()
        self.assertFalse(stage_root.exists())
        boot.write_bytes(b'expected')
        prepare()
        binary = stage_root / 'mc_probe'
        manifest = stage_root / 'software.json'
        first = [(p.stat().st_ino, p.read_bytes()) for p in (binary, manifest)]
        raw = file(stage_root / 'runs/earlier/raw.csv', b'prior attempt')
        bundle['client_group.py'] = base64.b64encode(b'updated launcher').decode()
        prepare()
        self.assertEqual((stage_root / 'client_group.py').read_bytes(), b'updated launcher')
        self.assertEqual([(p.stat().st_ino, p.read_bytes()) for p in (binary, manifest)], first)
        self.assertEqual(raw.read_bytes(), b'prior attempt')
        bundle['mc_probe.c'] = base64.b64encode(b'changed binary').decode()
        with self.assertRaisesRegex(ValueError, 'existing software manifest differs'):
            prepare()
        self.assertEqual([(p.stat().st_ino, p.read_bytes()) for p in (binary, manifest)], first)

    def test_server_manifest_records_real_libevent_and_workspace_binaries(self):
        ns = {'__name__': 'fixture'}
        exec(stage.prepare, ns)
        stage_root = self.root / 'followup'
        boot = file(self.root / 'boot', b'expected')
        file(stage_root / 'apt/memcached_fixture.deb', b'package')
        real = file(self.root / 'libs/libevent.so.7.1', b'event')
        alias = real.with_name('libevent.so.7')
        alias.symlink_to(real)
        runtime = file(self.root / host_service.RUNTIME, b'runtime')
        io_bin = file(self.root / host_service.IOKERNEL, b'io')
        bundle = {name: base64.b64encode(name.encode()).decode()
                  for name in stage.SOURCES['server']}

        def run_fake(cmd, cwd=None):
            if cmd[:2] == ['dpkg-deb', '-x']:
                file(cmd[-1] / 'usr/bin/memcached', b'memcached')
            if cmd[0] == 'cc':
                file(cwd / 'verified_compress', b'compress')
            if cmd[-2] == 'ldd' and cmd[0] == 'env' and 'LD_LIBRARY_PATH=' in cmd[1]:
                return f'libevent.so.7 => {alias} (0x1234)'
            return ''

        ns['run'] = run_fake
        with (patch.object(sys, 'stdin', io.StringIO(json.dumps(bundle))),
              patch.object(sys, 'stdout', io.StringIO())):
            ns['prepare_stage'](stage_root, 'server', 'expected', float('inf'), boot)
        manifest = json.loads((stage_root / 'software.json').read_text())
        for path, contents in ((real, b'event'), (alias, b'event'), (runtime, b'runtime'),
                               (io_bin, b'io'), (stage_root / host_service.MEMCACHED, b'memcached')):
            self.assertEqual(manifest[str(path)], digest(contents))

    def test_signal_during_group_spawn_reaps_registered_child(self):
        base = self.root / 'followup'
        boot = file(self.root / 'boot', client_group.BOOT.encode())
        file(base / 'mc_coordinated', b'binary')
        sched = file(base / 'schedules/case.tsv', b'schedule')
        items = [dict(cpu=8 + i, port=42100 + i, schedule=str(sched),
                      schedule_sha256=digest(b'schedule')) for i in range(2)]
        manifest = file(self.root / 'manifest', json.dumps(
            dict(ip=client_group.IP, timeout=10, items=items)).encode())
        popen = subprocess.Popen
        for sig in (signal.SIGTERM, signal.SIGHUP):
            started = []

            def spawn(argv, **kwargs):
                self.assertEqual(argv[:3], ['timeout', '-k', '2s'])
                self.assertGreater(float(argv[3][:-1]), 0)
                self.assertLessEqual(float(argv[3][:-1]), 10)
                self.assertTrue(kwargs['start_new_session'])
                child = popen([sys.executable, '-B', '-c', 'import time; time.sleep(30)'],
                              **kwargs)
                started.append(child)
                self.addCleanup(child.kill)
                os.kill(os.getpid(), sig)
                return child

            dest = base / 'runs' / f'case-{sig}'
            with (patch.object(client_group, 'BASE', base),
                  patch.object(client_group, 'BOOT_FILE', boot),
                  patch.object(client_group, 'LAUNCH_AT', float('inf')),
                  patch.object(client_group, 'STOP_AT', float('inf')),
                  patch.object(client_group.subprocess, 'Popen', side_effect=spawn)):
                self.assertEqual(client_group.run_group(manifest, dest), 1)
            self.assertEqual(len(started), 1)
            self.assertIsNotNone(started[0].poll())
            report = json.loads((dest / 'client-group.json').read_text())
            self.assertEqual(report['signal'], sig)
            self.assertEqual(report['reason'], 'signal')
            self.assertEqual(report['exits'], [started[0].returncode, None])

    def test_exited_watchdog_keeps_group_owned_until_worker_is_killed(self):
        base = self.root / 'followup'
        boot = file(self.root / 'boot', client_group.BOOT.encode())
        file(base / 'mc_coordinated', b'binary')
        sched = file(base / 'schedules/case.tsv', b'schedule')
        item = dict(cpu=8, port=42100, schedule=str(sched), schedule_sha256=digest(b'schedule'))
        manifest = file(self.root / 'manifest', json.dumps(
            dict(ip=client_group.IP, timeout=10, items=[item])).encode())
        dest = base / 'runs/case'
        watchdog = '''
import os
import signal
if os.fork() == 0:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.write(1, b'R')
    os.read(0, 1)
    os._exit(0)
os._exit(27)
'''
        popen, killpg = subprocess.Popen, os.killpg
        started = []
        escalated = []

        def spawn(argv, **kwargs):
            child = popen([sys.executable, '-B', '-c', watchdog],
                          **{**kwargs, 'stdin': subprocess.PIPE, 'stdout': subprocess.PIPE})
            started.append(child)
            self.addCleanup(child.wait, timeout=3)
            self.addCleanup(child.stdin.close)  # Release the worker if production cleanup fails.
            self.addCleanup(child.stdout.close)
            self.assertTrue(select.select([child.stdout], [], [], 3)[0])
            self.assertEqual(child.stdout.read(1), b'R')
            return child

        def signal_group(pgid, sig):
            if sig == signal.SIGKILL:
                exited = os.waitid(os.P_PID, pgid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
                self.assertEqual(exited.si_status, 27)
                escalated.append(pgid)
            killpg(pgid, sig)

        with (patch.object(client_group, 'BASE', base),
              patch.object(client_group, 'BOOT_FILE', boot),
              patch.object(client_group, 'LAUNCH_AT', float('inf')),
              patch.object(client_group, 'STOP_AT', float('inf')),
              patch.object(client_group.subprocess, 'Popen', side_effect=spawn),
              patch.object(client_group.os, 'killpg', side_effect=signal_group)):
            self.assertEqual(client_group.run_group(manifest, dest), 1)
        child, = started
        self.assertTrue(select.select([child.stdout], [], [], 3)[0], 'worker still alive')
        self.assertEqual(child.stdout.read(1), b'')
        self.assertEqual(escalated, [child.pid])
        self.assertEqual(child.returncode, 27)
        report = json.loads((dest / 'client-group.json').read_text())
        self.assertEqual(report['reason'], 'child_exit')
        self.assertEqual(report['exits'], [27])

    def test_readiness_binds_external_linux_stats_to_receipt(self):
        elf, event = digest(b'elf'), digest(b'event')
        receipt = dict(stack='linux', instance='case', port=42100, threads=1,
                       boot=host_service.BOOT, launch_token='token', pid=17,
                       server_elf_sha256=elf, libevent_sha256=event,
                       exe=dict(sha256=elf), mapped=dict(memcached=dict(sha256=elf),
                                                         libevent=dict(sha256=event)))

        def wait(proc):
            return remote_trial.wait_ready(proc, '/service', 'linux', 'case', 42100, 1, 'token')

        status = {'pid': '17', 'version': '1.6'}
        settings = {'num_threads': '1', 'tcpport': '42100'}
        with (patch.object(remote_trial, 'get', return_value=json.dumps(receipt)) as get,
              patch.object(remote_trial, 'stats', side_effect=[status, settings]) as stats):
            self.assertEqual(wait(Mock(poll=Mock(return_value=None))), (receipt, status, settings))
            self.assertTrue(get.call_args.args[1][-1].endswith('verified-server.json'))
            self.assertEqual([call.args for call in stats.call_args_list], [(42100,), (42100, True)])
        with (patch.object(remote_trial, 'get', return_value=json.dumps(receipt)),
              patch.object(remote_trial, 'stats', side_effect=[{**status, 'pid': '18'}, settings]),
              patch.object(remote_trial.time, 'sleep')):
            with self.assertRaisesRegex(RuntimeError, 'terminated before readiness'):
                wait(Mock(poll=Mock(side_effect=[None, 1])))
        with (patch.object(remote_trial, 'get', return_value=json.dumps({**receipt, 'launch_token': 'stale'})),
              patch.object(remote_trial, 'stats') as stats, patch.object(remote_trial.time, 'sleep')):
            with self.assertRaisesRegex(RuntimeError, 'terminated before readiness'):
                wait(Mock(poll=Mock(side_effect=[None, 1])))
            stats.assert_not_called()

    def test_junction_receipt_requires_guest_scope(self):
        elf, event, runtime = (digest(data) for data in (b'elf', b'event', b'runtime'))
        receipt = dict(stack='junction', instance='case', port=42100, threads=1,
                       boot=host_service.BOOT, launch_token='token', pid=17,
                       server_elf_sha256=elf, libevent_sha256=event, runtime_sha256=runtime,
                       exe=dict(sha256=runtime), mapped=dict(memcached=dict(sha256=elf),
                                                             libevent=dict(sha256=event)))
        args = ('junction', 'case', 42100, 1, 'token')
        with self.assertRaisesRegex(ValueError, 'lacks Junction guest mapping evidence'):
            remote_trial.verified_receipt(receipt, *args)
        receipt['mapping_scope'] = 'junction_guest'
        self.assertEqual(remote_trial.verified_receipt(receipt, *args), 17)

    def test_placement_fifo_is_rejected_at_import(self):
        source, placement = trial_fixture(self.root)
        os.mkfifo(placement)
        result = subprocess.run([sys.executable, '-B', str(source)], capture_output=True,
                                text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'expected a regular file: {placement}', result.stderr)

    def test_remote_upload_guards_boot_and_preserves_prior_paths(self):
        root = self.root / 'followup'
        target = root / 'schedules' / 'case.tsv'
        dest = root / 'runs' / 'case'
        data = b'schedule'

        def upload(boot, run=None, contents=data):
            args = ['upload', str(target), digest(contents), 'expected', 'inf']
            if run is not None:
                args.append(str(run))
            with (patch.object(Path, 'read_text', return_value=boot),
                  patch.object(sys, 'argv', args),
                  patch.object(sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(contents)))):
                exec(remote_trial.stage_schedule, {})

        with self.assertRaisesRegex(SystemExit, 'wrong upload host boot'):
            upload('wrong', dest)
        self.assertFalse(root.exists())
        upload('expected', dest)
        initial = target.stat()
        existing = file(dest / 'raw.csv', b'previous output')
        with self.assertRaises(FileExistsError):
            upload('expected', dest)
        upload('expected')
        with self.assertRaisesRegex(SystemExit, 'immutable upload differs'):
            upload('expected', contents=b'different schedule bytes')
        self.assertEqual(target.read_bytes(), data)
        self.assertEqual(target.stat().st_ino, initial.st_ino)
        self.assertEqual(existing.read_bytes(), b'previous output')

    def test_controller_stop_cannot_touch_a_prior_service(self):
        service = self.root / 'services' / 'case'
        file(service / 'launch.json', b'{"launch_token":"original"}')
        read_text = Path.read_text

        def boot(path):
            return 'expected' if str(path) == '/proc/sys/kernel/random/boot_id' else read_text(path)

        def stop(token):
            with (patch.object(Path, 'read_text', boot),
                  patch.object(sys, 'argv', ['stop', str(service), token, 'expected', 'stop'])):
                exec(remote_trial.stop_owned, {})

        with self.assertRaisesRegex(SystemExit, 'does not belong'):
            stop('other')
        self.assertFalse((service / 'STOP').exists())
        stop('original')
        first = (service / 'STOP').stat()
        stop('original')
        second = (service / 'STOP').stat()
        self.assertEqual((first.st_ino, first.st_mtime_ns), (second.st_ino, second.st_mtime_ns))

    def test_single_records_timeout_partial_and_missing_data(self):
        partial = b'partial,response\n'
        schedule_bytes = (b'ordinal\tcycle\tarm\tposition\tconn\toffset_ns\tkey\n'
                          b'0\t0\tA\t-1\t1\t0\t2\n'
                          b'1\t0\tA\t1\t0\t250000\t4\n')
        header = (b'ordinal,cycle,arm,position,conn,offset_ns,key,intended_ns,release_ns,write_ns,'
                  b'completion_ns,status\n')
        first = b'0,0,A,-1,1,0,2,1000000,1000001,1000002,1000003,ok\n'
        second = b'1,0,A,1,0,250000,4,1250000,1250001,1250002,1250003,ok\n'
        valid = header + first + second
        cases = [
            ('partial', 'timeout', partial, None),
            ('missing', 'timeout', b'', None),
            ('verified', 0, valid, None),
            ('bad-header', 0, partial, 'invalid raw CSV header'),
            ('truncated', 0, header + first, 'missing raw CSV row at ordinal 1'),
            ('torn', 0, valid[:-2], 'unterminated record'),
            ('duplicate', 0, header + first + first, 'raw CSV row at ordinal 1 does not match saved schedule'),
            ('extra', 0, valid + second, 'extra raw CSV row at ordinal 2'),
            ('zero-completion', 0, valid.replace(b'1250003,ok', b'0,ok'),
             'invalid timestamp order at ordinal 1'),
            ('reversed-timestamps', 0, valid.replace(b'1250001,1250002', b'1250002,1250001'),
             'invalid timestamp order at ordinal 1'),
            ('shifted-origin', 0, header + first + b'1,0,A,1,0,250000,4,1250010,1250011,1250012,1250013,ok\n',
             'inconsistent schedule origin at ordinal 1'),
            ('unverified', 0, valid, None),
            ('nonzero', 42, valid, None),
        ]
        for name, outcome, copied, validation_error in cases:
            with self.subTest(name=name):
                def run(argv, **kw):
                    command = argv[-1]
                    if command.startswith('cat '):
                        kw['stdout'].write(copied)
                        if outcome == 'timeout':
                            raise subprocess.TimeoutExpired(argv, kw['timeout'])
                        return subprocess.CompletedProcess(argv, 0)
                    if 'stdout' in kw:
                        if outcome == 'timeout':
                            raise subprocess.TimeoutExpired(argv, kw['timeout'])
                        return subprocess.CompletedProcess(argv, outcome)
                    self.assertIsNotNone(kw['stdin'])
                    return subprocess.CompletedProcess(argv, 0)

                def get(host, args, timeout):
                    if outcome == 'timeout' or name == 'unverified':
                        raise subprocess.CalledProcessError(1, args)
                    return digest(copied) + '  remote.csv\n'

                with (patch.object(remote_trial, 'raw', self.root),
                      patch.object(remote_trial, 'check_live'),
                      patch.object(remote_trial, 'schedule',
                                   side_effect=lambda path, *a, **kw: path.write_bytes(schedule_bytes)),
                      patch.object(remote_trial.subprocess, 'run', side_effect=run),
                      patch.object(remote_trial, 'get', side_effect=get)):
                    report = remote_trial.single(name, 'linux', 'e1', 42100, 0, 250, 25, 1, 7)
                dest = self.root / 'trials' / name
                self.assertEqual(report, json.loads((dest / 'trial.json').read_text()))
                self.assertEqual(report['complete'], name == 'verified')
                self.assertEqual(report['raw_complete'], name == 'verified')
                self.assertEqual(report['exit'] == 0, name == 'verified')
                self.assertEqual(report['ssh_exit'], None if outcome == 'timeout' else outcome)
                self.assertEqual(report['raw_missing'], not copied)
                self.assertEqual(report['raw_transfer_verified'], outcome != 'timeout' and name != 'unverified')
                if validation_error:
                    self.assertIn(f'raw schedule validation: {validation_error}', report['raw_errors'])
                if copied:
                    self.assertEqual(report['raw_sha256'], digest(copied))
                    self.assertEqual((self.root / report['raw']).read_bytes(), copied)
                else:
                    self.assertFalse((dest / 'raw.csv').exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)

"""Offline stdlib check. All host commands and child operations are simulated."""
import contextlib
import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
import host_redis as host


PID = 1234
PORT = 42042
ELF = b'\x7fELF\x02\x01\x01' + bytes(9) + b'\x03\x00\x3e\x00' + b'fixture'
VERSION = 'Redis server v=7.0.15 sha=00000000:0 malloc=jemalloc bits=64 build=fixture'
NET = [{
    'ifname': host.NIC, 'ifindex': 5, 'flags': ['UP', 'LOWER_UP'],
    'addr_info': [{'family': 'inet', 'local': host.IP, 'prefixlen': 24, 'scope': 'global'}],
}]


def read_json(path):
    return json.loads(path.read_text())


def mapping(path, inode=None):
    info = path.stat()
    device = f'{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}'
    return f'1000-2000 r-xp 00000000 {device} {inode or info.st_ino} {path}\n'


class Fixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.tree = self.root / 'redis-bin'
        self.elf = self.tree / 'usr/bin/redis-server.real'
        self.elf.parent.mkdir(parents=True)
        self.elf.write_bytes(ELF)
        self.elf.chmod(0o700)
        self.alias = self.elf.with_name('redis-server')
        self.alias.symlink_to(self.elf.name)
        self.lib = self.tree / 'usr/lib/x86_64-linux-gnu/libfixture.so'
        self.lib.parent.mkdir(parents=True)
        self.lib.write_bytes(b'fixture dependency')
        self.loader = self.lib.with_name('ld-linux-x86-64.so.2')
        self.loader.write_bytes(b'fixture interpreter')
        self.pin = {str(self.alias): hashlib.sha256(ELF).hexdigest(),
                    str(self.lib): hashlib.sha256(self.lib.read_bytes()).hexdigest(),
                    str(self.loader): hashlib.sha256(self.loader.read_bytes()).hexdigest()}
        self.manifest = self.root / 'redis-software.json'
        self.manifest.write_text(json.dumps(self.pin))

        self.proc = self.root / 'proc'
        self.boot = self.proc / 'sys/kernel/random/boot_id'
        self.boot.parent.mkdir(parents=True)
        self.boot.write_text(host.BOOT + '\n')
        self.modules = self.root / 'modules'
        self.modules.mkdir()
        self.prefs = {'flavor': 'clean', 'net': NET}
        self.elapsed = 0.0
        self.running = False
        self.dead = False
        self.term_at = None
        self.signals = []
        self.requests = []
        self.child = mock.Mock(pid=PID)
        self.child.wait.side_effect = self.wait_child

        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for name, value in [('PROC', self.proc), ('SYS_MODULE', self.modules), ('CUTOFF', 3000)]:
            stack.enter_context(mock.patch.object(host, name, value))
        stack.enter_context(mock.patch.object(host.platform, 'uname', return_value=types.SimpleNamespace(
            system='Linux', machine='x86_64', release='fixture kernel', node='fixture')))
        stack.enter_context(mock.patch.object(host.time, 'monotonic', side_effect=lambda: self.elapsed))
        stack.enter_context(mock.patch.object(host.time, 'time', side_effect=lambda: self.elapsed))
        stack.enter_context(mock.patch.object(host.time, 'sleep', side_effect=self.advance))
        stack.enter_context(mock.patch.object(host.os, 'sched_getaffinity', self.affinity, create=True))
        stack.enter_context(mock.patch.object(host.os, 'waitid', self.waitid, create=True))
        for constant, value in [('P_PID', 1), ('WEXITED', 2), ('WNOHANG', 4), ('WNOWAIT', 8)]:
            stack.enter_context(mock.patch.object(host.os, constant, value, create=True))
        self.killer = stack.enter_context(mock.patch.object(host.os, 'killpg', side_effect=self.kill_group))
        self.runner = stack.enter_context(mock.patch.object(host.subprocess, 'run', side_effect=self.run_command))
        self.launcher = stack.enter_context(mock.patch.object(host.subprocess, 'Popen', side_effect=self.spawn))

    def affinity(self, tid):
        if tid == 0:
            return self.prefs.get('cpus', {4, 5, 6, 7})
        return {5} if self.prefs['flavor'] == 'affinity' and tid == PID + 1 else {4}

    def waitid(self, group, pid, options):
        self.assertEqual((group, pid, options), (1, PID, 14))
        return object() if self.dead else None

    def wait_child(self, *, timeout):
        self.assertEqual(timeout, host.KILL_GRACE)
        if self.prefs['flavor'] == 'unreapable':
            raise subprocess.TimeoutExpired('fixture', timeout)
        self.assertTrue(self.dead)
        return self.prefs.get('returncode', -signal.SIGKILL if self.prefs['flavor'] == 'stubborn' else 0)

    def kill_group(self, pid, sig):
        self.assertEqual(pid, PID)
        self.signals.append(sig)
        if sig is signal.SIGTERM:
            self.term_at = self.elapsed
            if self.prefs['flavor'] not in ('stubborn', 'unreapable'):
                self.dead = True
        elif sig is signal.SIGKILL:
            self.dead = True

    def run_command(self, argv, **kwargs):
        self.requests.append(argv)
        self.assertEqual(kwargs['timeout'], 5)
        self.assertEqual(kwargs['env']['LC_ALL'], 'C')
        if argv[0] == host.IP_TOOL:
            self.assertEqual(argv[1:], ['-j', '-4', 'address', 'show'])
            stdout = json.dumps(self.prefs['net'])
        else:
            self.assertEqual(len(kwargs['pass_fds']), 1)
            self.assertEqual(argv[0], f'/proc/self/fd/{kwargs["pass_fds"][0]}')
            self.assertEqual(os.fstat(kwargs['pass_fds'][0]).st_ino, self.elf.stat().st_ino)
            self.assertEqual(kwargs['env']['LD_LIBRARY_PATH'], f'{self.lib.parent}:{self.lib.parent.parent}')
            if argv[1:] == ['--version']:
                stdout = self.prefs.get('version', VERSION) + '\n'
            else:
                self.assertEqual(argv[1:], [])
                self.assertEqual(kwargs['env']['LD_TRACE_LOADED_OBJECTS'], '1')
                stdout = f'linux-vdso.so.1 (0x1)\nlibfixture.so => {self.lib} (0x2)\n'
                stdout += f'{self.loader} (0x3)\n'
                stdout += self.prefs.get('extra_trace', '')
        return subprocess.CompletedProcess(argv, 0, stdout)

    def spawn(self, argv, **kwargs):
        self.running = True
        folder = kwargs['cwd']
        self.assertTrue(kwargs['start_new_session'])
        self.assertEqual(kwargs['env'], {'LC_ALL': 'C'})
        fd, = kwargs['pass_fds']
        self.assertEqual(os.fstat(fd).st_ino, self.elf.stat().st_ino)
        self.assertEqual(argv[:5], [host.TASKSET, '-c', '4', host.ENV,
                                    f'LD_LIBRARY_PATH={self.lib.parent}:{self.lib.parent.parent}'])
        service_argv = argv[5:]
        self.assertEqual(service_argv, [
            f'/proc/self/fd/{fd}', '--bind', host.IP, '--port', str(PORT),
            '--protected-mode', 'no', '--save', '', '--appendonly', 'no',
            '--cluster-enabled', 'no', '--daemonize', 'no', '--supervised', 'no',
            '--dir', str(folder), '--io-threads', '1', '--io-threads-do-reads',
            'no', '--set-proc-title', 'no',
        ])
        flavor = self.prefs['flavor']
        proc = self.proc / str(PID)
        for subdir in ('task', 'fd', 'net'):
            (proc / subdir).mkdir(parents=True, exist_ok=True)
        for tid in (PID, PID + 1):
            (proc / 'task' / str(tid)).mkdir(exist_ok=True)
        fields = ['R', '100', str(PID), str(PID)] + ['0'] * 15 + ['43210']
        (proc / 'stat').write_text(f'{PID} (redis) ' + ' '.join(fields) + '\n')
        if flavor == 'wrong_exe':
            other = self.root / 'wrong-executable'
            other.write_bytes(ELF)
            self.assertNotEqual(other.stat().st_ino, os.fstat(fd).st_ino)
            other.replace(self.elf)
        (proc / 'exe').symlink_to(self.elf)
        if flavor == 'argv':
            service_argv[2] = '127.0.0.1'
        (proc / 'cmdline').write_bytes(('\0'.join(service_argv) + '\0').encode())
        (proc / 'fd/3').symlink_to('socket:[2468]')
        tcp = ' 0: 01010A0A:A43A 00000000:0000 0A 0:0 0:0 0 1000 0 2468\n'
        if flavor == 'listener':
            tcp = tcp.replace('01010A0A', '00000000')
        (proc / 'net/tcp').write_text('header\n' + tcp)
        (proc / 'net/tcp6').write_text('header\n')
        maps = mapping(self.elf) + mapping(self.loader)
        if flavor != 'missing_library':
            inode = self.lib.stat().st_ino + 1 if flavor == 'wrong_inode' else None
            maps += mapping(self.lib, inode=inode)
        if flavor == 'unlisted_library':
            extra = self.lib.parent / 'other.so'
            extra.write_bytes(b'unpinned dependency')
            maps += mapping(extra)
        if flavor == 'changed_library':
            self.lib.write_bytes(b'changed after preflight')
        (proc / 'maps').write_text(maps)
        if flavor not in ('startup_timeout', 'early_exit'):
            kwargs['stdout'].write(b'1234:M * Ready to accept connections tcp\n')
        elif flavor == 'early_exit':
            self.dead = True
            self.prefs['returncode'] = 78
            kwargs['stdout'].write(b'1234:M # address already in use\n')
        return self.child

    def advance(self, seconds):
        self.elapsed += seconds
        stop_at = self.prefs.get('stop_at', 1.2)
        if self.running and self.elapsed >= stop_at and self.prefs['flavor'] != 'watchdog':
            state_path = self.epoch / 'state.json'
            if state_path.exists() and read_json(state_path)['phase'] == 'ready':
                (self.epoch / 'stop').touch(exist_ok=True)

    @property
    def epoch(self):
        return self.root / 'redis-epochs/fixture'

    def execute(self, flavor='clean'):
        self.prefs['flavor'] = flavor
        args = host.parse_args(['fixture', str(PORT), '15', '4'])
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            code = host.run_epoch(self.root, args, [])
        return code, read_json(self.epoch / 'receipt.json'), stderr.getvalue()

    def test_clean_epoch_and_duplicate(self):
        code, receipt, stderr = self.execute()
        self.assertEqual((code, stderr, receipt['reason'], receipt['returncode']), (0, '', 'requested', 0))
        self.assertEqual(receipt, read_json(self.epoch / 'state.json'))
        self.assertEqual(receipt['software']['version'], VERSION)
        self.assertEqual(receipt['host']['network']['interface'], host.NIC)
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(self.signals, [signal.SIGTERM, signal.SIGKILL])
        self.child.wait.assert_called_once_with(timeout=host.KILL_GRACE)
        process = read_json(self.epoch / receipt['process'])
        self.assertEqual((process['pid'], process['pgid'], process['sid'], process['start_ticks']),
                         (PID, PID, PID, 43210))
        self.assertEqual(process['thread_affinity'], {str(PID): [4], str(PID + 1): [4]})
        self.assertEqual({item['path']: item['sha256'] for item in process['files']},
                         {str(self.elf): self.pin[str(self.alias)], str(self.lib): self.pin[str(self.lib)],
                          str(self.loader): self.pin[str(self.loader)]})
        with self.assertRaises(FileExistsError):
            host.owned_epoch(self.root, 'fixture')
        self.assertEqual(receipt, read_json(self.epoch / 'receipt.json'))
        self.assertEqual(sorted(path.name for path in self.epoch.iterdir()),
                         ['process.json', 'receipt.json', 'service.log', 'state.json', 'stop'])

    def test_boot_guard(self):
        self.boot.write_text('wrong boot')
        self.assert_preflight_failure('unexpected boot')
        self.runner.assert_not_called()

    def test_module_guard(self):
        (self.modules / 'fake_idle').mkdir()
        self.assert_preflight_failure('custom scheduler modules')

    def test_cpu_guard(self):
        self.prefs['cpus'] = {5, 6, 7}
        self.assert_preflight_failure('CPU 4 unavailable')

    def test_exact_last_launch(self):
        with mock.patch.object(host,'LAUNCH_BY',100):
            self.elapsed=100
            self.assert_preflight_failure('07:15 ET launch cutoff')

    def test_late_preflight(self):
        original=host.check_software
        def verify(*args,**kwargs):
            result=original(*args,**kwargs)
            self.elapsed=100
            return result
        with mock.patch.object(host,'LAUNCH_BY',100), mock.patch.object(host,'check_software',side_effect=verify):
            self.assert_preflight_failure('07:15 ET launch cutoff')

    def test_cutoff(self):
        self.elapsed = host.CUTOFF - 20
        self.assert_preflight_failure('would overrun')
        self.runner.assert_not_called()

    def test_dedicated_address_guard(self):
        self.prefs['net'] = [dict(NET[0], ifname='eth0')]
        self.assert_preflight_failure('expected 10.10.1.1/24')

    def test_wrong_elf_hash(self):
        self.pin[str(self.alias)] = '0' * 64
        self.manifest.write_text(json.dumps(self.pin))
        self.assert_preflight_failure('SHA-256 mismatch')

    def test_escape_via_staged_link(self):
        self.alias.unlink()
        self.alias.symlink_to(self.boot)
        self.assert_preflight_failure('escapes staging tree')

    def test_version_guard(self):
        self.prefs['version'] = 'Redis server v=6.0.19'
        self.assert_preflight_failure('expected staged Redis 7')

    def test_dependency_hash_guard_before_version(self):
        self.lib.write_bytes(b'wrong dependency')
        self.assert_preflight_failure('SHA-256 mismatch')
        self.assertEqual(len(self.requests), 2)

    def test_loader_missing_dependency(self):
        self.prefs['extra_trace'] = 'libmissing.so => not found\n'
        self.assert_preflight_failure('unresolved loader dependency')

    def assert_preflight_failure(self, fragment):
        code, receipt, stderr = self.execute()
        self.assertEqual(code, 1)
        self.assertIsNone(receipt['pid'])
        self.assertIn(fragment, receipt['errors'][0])
        self.assertIn(fragment, stderr)
        self.launcher.assert_not_called()
        self.killer.assert_not_called()

    def assert_child_failure(self, flavor, fragment):
        code, receipt, stderr = self.execute(flavor)
        self.assertEqual(code, 1)
        self.assertEqual(receipt['pid'], PID)
        self.assertIn(fragment, '\n'.join(receipt['errors']))
        self.assertIn(fragment, stderr)
        self.assertEqual(self.signals, [signal.SIGTERM, signal.SIGKILL])
        self.child.wait.assert_called_once_with(timeout=host.KILL_GRACE)
        return receipt

    def test_wrong_executed_inode(self):
        self.assert_child_failure('wrong_exe', 'executed ELF differs')

    def test_wrong_exact_argv(self):
        self.assert_child_failure('argv', 'child argv differs')

    def test_wrong_child_cpu(self):
        self.assert_child_failure('affinity', 'child thread affinity differs')

    def test_wrong_listener(self):
        self.assert_child_failure('listener', 'expected sole Redis listener')

    def test_missing_dependency_mapping(self):
        self.assert_child_failure('missing_library', 'missing live mappings')

    def test_unlisted_mapped_dependency(self):
        self.assert_child_failure('unlisted_library', 'no SHA-256 pin')

    def test_wrong_mapped_inode(self):
        receipt = self.assert_child_failure('wrong_inode', 'mapped inode differs')
        self.assertIn(str(self.lib), receipt['process']['maps'])

    def test_dependency_changed_after_hash(self):
        self.assert_child_failure('changed_library', 'preflight file changed')

    def test_failed_start_logs_and_exit(self):
        receipt = self.assert_child_failure('early_exit', 'exited before a stop request')
        self.assertEqual(receipt['returncode'], 78)
        self.assertIn('address already in use', (self.epoch / 'service.log').read_text())

    def test_readiness_timeout(self):
        self.assert_child_failure('startup_timeout', 'readiness timed out')
        self.assertLess(self.term_at, 11)

    def test_runtime_timeout(self):
        receipt = self.assert_child_failure('watchdog', 'watchdog expired')
        self.assertEqual(receipt['reason'], 'watchdog')
        self.assertGreaterEqual(self.term_at, 15)
        self.assertLess(self.term_at, 15.2)

    def test_term_timeout(self):
        receipt = self.assert_child_failure('stubborn', 'TERM grace period')
        self.assertTrue(receipt['cleanup']['term_timed_out'])
        self.assertEqual(receipt['returncode'], -signal.SIGKILL)
        self.assertGreaterEqual(self.elapsed - self.term_at, host.TERM_GRACE)
        self.assertLess(self.elapsed - self.term_at, host.TERM_GRACE + 0.2)

    def test_bounded_reap_failure(self):
        receipt = self.assert_child_failure('unreapable', 'cleanup TimeoutExpired')
        self.assertIsNone(receipt['returncode'])

    def test_epoch_parent_symlink(self):
        (self.root / 'redis-epochs').symlink_to(self.modules)
        with self.assertRaisesRegex(host.EpochError, 'unsafe epoch parent'):
            host.owned_epoch(self.root, 'unsafe')
        self.assertEqual(list(self.modules.iterdir()), [])


class Validation(unittest.TestCase):
    def test_cli(self):
        args = host.parse_args(['one', '47999', '1800', '7', '--threads', '4'])
        self.assertEqual((args.epoch, args.port, args.seconds, args.cpu, args.threads),
                         ('one', 47999, 1800, 7, 4))
        for argv in [
            ['../outside', '42000', '15', '4'], ['bad/name', '42000', '15', '4'],
            ['one', '41999', '15', '4'], ['one', '48000', '15', '4'],
            ['one', '42000', '14', '4'], ['one', '42000', '1801', '4'],
            ['one', '42000', '15', '3'], ['one', '42000', '15', '8'],
            ['one', '42000', '15', '4-7'], ['one', '42000', '15', '4', '--threads', '8'],
        ]:
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    host.parse_args(argv)

    def test_dedicated_address(self):
        self.assertEqual(host.check_data_ip(NET)['ifindex'], 5)
        wrong_prefix = dict(NET[0], addr_info=[dict(NET[0]['addr_info'][0], prefixlen=16)])
        for input_data in ([], NET * 2, [wrong_prefix], [dict(NET[0], flags=[])]):
            with self.subTest(input_data=input_data), self.assertRaises(host.EpochError):
                host.check_data_ip(input_data)

    def test_root_cli_rejected_before_epoch(self):
        argv = ['host_redis.py', 'epoch', '42000', '15', '4']
        with mock.patch.object(sys, 'argv', argv), mock.patch.object(host.os, 'getuid', return_value=0), \
                mock.patch.object(host.signal, 'signal'), \
                mock.patch.object(host, 'owned_epoch') as create, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(host.main(), 1)
            create.assert_not_called()


if __name__ == '__main__':
    unittest.main()

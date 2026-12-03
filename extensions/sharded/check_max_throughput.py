"""Offline coverage for the sharded capacity protocol and its evidence replay."""
from collections import Counter
from contextlib import contextmanager, nullcontext, redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, call, mock_open, patch

import max_throughput as driver
import run_case

HOSTS = run_case.hosts
CONTEXT = {role: {'uid': 1234, 'cwd': '/users/jahnke'} for role in driver.ROLES}
SCHEDULER = {'pid': 42, 'boot': driver.BOOTS['server'], 'start_ticks': '123456'}
PASS = dict(valid=True, timely=True, sustainable=True, within_rate=True, network_clean=True,
            adverse=False, interior_shortfall_streak=0)
FAIL = dict(valid=True, timely=True, sustainable=False, within_rate=False, network_clean=True,
            adverse=True, interior_shortfall_streak=2)
BROKEN = dict(valid=False)
STAGED_SERVER = {
    'bench/observe_server.py': '83c50b735c6312d196a0f21b449dfd9906d79d904950d122cc09a81194d22cae',
    'baseline/lib/caladan/iokerneld': '79f43446fe6906a70e5723a68f836ce202760f37627b40ec4673abd2c0f7bb45',
}


def study(size, thresholds, overrides=None):
    results = {}
    while True:
        case, report = driver.plan(size, results)
        if case is None:
            return list(results), report
        default = PASS if case.mode == 'linux' or case.rate <= thresholds[case.mode] else FAIL
        row = (overrides or {}).get((case.mode, case.rate, case.rep), default)
        results[case] = row


def snapshots(stack):
    records = {}
    for role, host in HOSTS.items():
        has_address = stack != 'junction' or role == 'client'
        records[role] = dict(
            boot=host['boot'], bdf=host['bdf'], mac=host['data_mac'], speed=25000, mtu=1500,
            carrier='1', busy=[], cgroup_v2=True, config=driver.CONFIG, counters={'rx_packets': 3, 'rx_dropped': 0},
            timer=f'ActiveState=active\nSubState=waiting\nTriggers={driver.TIMER}.service',
            guard=('Restart=on-failure\nExecStart=/run/junction-dec02-extra-329924/host-lifecycle.py clean '
                   '/run/junction-dec02-extra-329924/placement.json ' + role),
            addresses=[[host['ipv4'], 24]] if has_address else [],
            route=[{'dev': host['logical_interface'], 'prefsrc': host['ipv4']}] if has_address else [])
    argv = driver.expected_scheduler(HOSTS['server'])
    records['server']['scheduler'] = dict(pid=SCHEDULER['pid'], start_ticks=SCHEDULER['start_ticks'],
                                         exe=argv[0], argv=argv)
    return records


def deployment_get(hosts, identity, stage, changed=None):
    deployed = driver.hashes_by_role(hosts, identity, stage)
    server = hosts['server']['root']
    for name, digest in STAGED_SERVER.items():
        deployed['server'][f'{server}/{name}'] = '0' * 64 if name == changed else digest

    def get(role, argv):
        if argv[:2] == ['sha256sum', '--']:
            return '\n'.join(f'{deployed[role][name]}  {name}' for name in argv[2:])
        if argv == ['lscpu', '-p=CPU,CORE,SOCKET,NODE'] and role == 'client':
            return stage['placement']
        if argv[:2] == ['python3', '-c']:
            return json.dumps(CONTEXT[role])
        raise AssertionError(f'unexpected deployment probe for {role}: {argv}')

    return get


class Science(unittest.TestCase):
    def test_independent_tracks_and_confirmations(self):
        order, result = study(4096, {'direct': 288000, 'native': 432000})
        cases = [(c.mode, c.rate, c.rep) for c in order]
        self.assertEqual(cases[:8], [
            ('direct', 384000, 1), ('native', 384000, 1),
            ('direct', 345600, 1), ('native', 432000, 1),
            ('direct', 288000, 1), ('native', 480000, 1),
            ('native', 432000, 2), ('direct', 288000, 2),
        ])
        self.assertEqual(cases[8:14], [
            ('native', 480000, 2), ('direct', 345600, 2),
            ('direct', 288000, 3), ('native', 432000, 3),
            ('direct', 345600, 3), ('native', 480000, 3),
        ])
        self.assertEqual(Counter(c.rate for c in order if c.mode == 'linux'), {432000: 3, 600000: 3})
        self.assertTrue(all(c.mode == 'linux' for c in order[14:]))
        self.assertEqual(result['ordinal'], 'native_higher')
        self.assertTrue(result['planned_complete'])
        self.assertEqual(len(set(c.port for c in order)), len(order))
        observed = {c: PASS if c.rate <= {'direct': 288000, 'native': 432000}[c.mode] else FAIL
                    for c in order[:14]}
        next_case, partial = driver.plan(4096, observed)
        self.assertEqual(next_case, driver.Case('linux', 4096, 432000, 1))
        self.assertEqual(partial['arms']['direct']['lower'], 288000)
        self.assertIsNone(partial['arms']['direct']['upper'])
        self.assertEqual(partial['arms']['direct']['upper_status'], 'reference_pending')
        _, swapped = study(4096, {'direct': 432000, 'native': 288000})
        self.assertEqual(swapped['ordinal'], 'direct_higher')

    def test_64_ladder_and_shared_reference(self):
        order, result = study(64, {'direct': 520000, 'native': 520000})
        self.assertEqual(tuple(c.rate for c in order if c.mode == 'direct' and c.rep == 1),
                         (192000, 240000, 288000, 345600, 384000, 432000, 480000, 520000, 560000))
        ref = [c for c in order if c.mode == 'linux']
        self.assertEqual([(c.rate, c.rep) for c in ref], [(700000, n) for n in (1, 2, 3)])
        self.assertEqual(ref[0].rate * (2 + 5), 4_900_000)
        self.assertEqual(result['ordinal'], 'unresolved')
        self.assertEqual(result['arms']['native']['reference_support'], 3)
        _, right_censored = study(64, {'direct': 560000, 'native': 560000})
        self.assertEqual(right_censored['arms']['direct']['upper_status'], 'ceiling_sustained')
        self.assertIsNone(right_censored['arms']['direct']['upper'])
        self.assertEqual(study(4096, {'direct': 288000, 'native': 345600})[1]['ordinal'], 'unresolved')

    def test_failed_pacing_mixed_or_unconfirmed_bounds(self):
        thresholds = {'direct': 288000, 'native': 432000}
        samples = (
            # No favorable replacement of the first adverse or broken attempt.
            (('direct', 345600, 2), BROKEN, 'incomplete'),
            (('direct', 345600, 1), BROKEN, 'incomplete'),
            (('direct', 345600, 3), {**FAIL, 'timely': False}, 'client_pacing'),
            (('direct', 345600, 2), {**FAIL, 'network_clean': False}, 'network_evidence'),
            (('direct', 345600, 3), {**FAIL, 'interior_shortfall_streak': 1}, 'mixed_or_nonadverse'),
            (('direct', 345600, 3), {**FAIL, 'within_rate': True}, 'mixed_or_nonadverse'),
            (('direct', 345600, 3), PASS, 'mixed_or_nonadverse'),
            (('linux', 432000, 2), {**PASS, 'within_rate': False}, 'reference_failed'),
            (('linux', 432000, 2), {**PASS, 'timely': False}, 'reference_failed'),
            (('linux', 432000, 2), BROKEN, 'reference_failed'),
        )
        for key, value, status in samples:
            with self.subTest(key=key, status=status):
                order, result = study(4096, thresholds, {key: value})
                self.assertEqual(result['arms']['direct']['upper_status'], status)
                self.assertEqual(result['arms']['direct']['lower'], 288000)
                self.assertIsNone(result['arms']['direct']['upper'])
                self.assertEqual(result['arms']['native']['upper'], 480000)
                self.assertNotIn(4, (c.rep for c in order))
        _, no_lower = study(4096, thresholds, {('direct', 288000, 3): BROKEN})
        self.assertIsNone(no_lower['arms']['direct']['lower'])
        self.assertEqual(no_lower['arms']['direct']['upper'], 345600)
        self.assertEqual(no_lower['ordinal'], 'unresolved')

class Commands(unittest.TestCase):
    def test_original_command_parity(self):
        class ReadyToLaunch(Exception):
            pass

        responses = {'ip': '10.10.1.1/24', 'sudo': driver.expected_scheduler(HOSTS['server'])[0],
                     'id': str(CONTEXT['server']['uid']), 'mkdir': ''}

        def fake_get(role, argv):
            return HOSTS[role]['boot'] if argv[0] == 'cat' else responses[argv[0]]

        def capture(_, receipt):
            raise ReadyToLaunch(receipt)

        for mode in ('direct', 'native', 'linux'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                case = driver.Case(mode, 4096, 432000 if mode == 'linux' else 384000, 1)
                (root / 'current-scheduler.json').write_text('{"pid": 42}')
                cli = ['run_case.py', case.ident, mode, str(case.size), str(case.rate), str(case.port)]
                with (patch.object(run_case, 'e', root), patch.object(run_case, 'ops', root),
                      patch.object(sys, 'argv', cli), patch.object(run_case, 'get', side_effect=fake_get),
                      patch.object(run_case.time, 'time', return_value=1796250000),
                      patch.object(run_case, 'save', side_effect=capture)):
                    with self.assertRaises(ReadyToLaunch) as planned:
                        run_case.main()
                receipt, = planned.exception.args
                new = driver.commands(case, HOSTS, receipt['remote'], 42, CONTEXT['server']['uid'])
                self.assertEqual(new, {role: receipt[role + '_argv'] for role in driver.ROLES})

    def test_live_witnesses_and_guard(self):
        good = snapshots('junction')
        driver.check_probe(HOSTS, 'junction', SCHEDULER, good)
        for field, value in (('speed', 10000), ('mtu', 9000), ('busy', ['999']),
                             ('timer', 'ActiveState=inactive'), ('boot', 'wrong'), ('config', 'wrong'),
                             ('cgroup_v2', False)):
            with self.subTest(field=field):
                bad = snapshots('junction')
                bad['server'][field] = value
                with self.assertRaises(ValueError):
                    driver.check_probe(HOSTS, 'junction', SCHEDULER, bad)
        stale = {**SCHEDULER, 'start_ticks': '123457'}
        with self.assertRaisesRegex(ValueError, 'scheduler'):
            driver.check_probe(HOSTS, 'junction', stale, good)
        drops = snapshots('junction')
        drops['server']['counters']['rx_dropped'] += 1
        self.assertFalse(driver.counter_changes(good, drops)[0])
        self.assertTrue(driver.can_start(driver.LAUNCH_AT - 97))
        self.assertFalse(driver.can_start(driver.LAUNCH_AT - 96))
        self.assertFalse(driver.can_start(driver.STOP_AT))
        for name in ('HOST_PROBE', 'EXEC_GATE', 'SEAL_AND_HASH'):
            compile(getattr(driver, name), name, 'exec')
        case = driver.Case('native', 4096, 384000, 1)
        with tempfile.TemporaryDirectory() as tmp:
            trial = driver.start_record(Path(tmp), case, 1, HOSTS, SCHEDULER, CONTEXT)
        for role in driver.ROLES:
            command = trial['launch_argv'][role]
            self.assertIn('--property=KillMode=control-group', command)
            self.assertIn('--property=TimeoutStopSec=3s', command)
            self.assertIn('--property=SendSIGKILL=yes', command)
            self.assertIn('--property=RuntimeMaxSec=' + ('89s' if role == 'client' else '59s'), command)
            self.assertEqual(command[-len(trial[role + '_argv']):], trial[role + '_argv'])
        script = compile(driver.EXEC_GATE, 'gate', 'exec')
        args = ['gate', driver.BOOTS['server'], '/unused', str(driver.LAUNCH_AT), str(driver.STOP_AT),
                '59', 'original-echo']
        with (patch.object(sys, 'argv', args), patch.object(Path, 'read_text', return_value=args[1]),
              patch.object(Path, 'is_dir', return_value=True), patch.object(Path, 'exists', return_value=False),
              patch.object(Path, 'open', mock_open()), patch.object(os, 'execvp') as replace):
            with patch.object(driver.time, 'time', return_value=driver.LAUNCH_AT - 64):
                exec(script, {})
            replace.assert_called_once_with('original-echo', ['original-echo'])
            with patch.object(driver.time, 'time', return_value=driver.LAUNCH_AT - 63):
                with self.assertRaisesRegex(SystemExit, 'gate closed'):
                    exec(script, {})
            with patch.object(Path, 'exists', return_value=True):
                with self.assertRaisesRegex(SystemExit, 'gate closed'):
                    exec(script, {})
            self.assertEqual(replace.call_count, 1)

    def test_host_probe_addressless_server_and_missing_interface(self):
        host = HOSTS['server']
        dev = host['logical_interface']
        args = ['probe', 'server', host['boot'], dev, driver.TIMER, '', '']
        files = {'boot_id': host['boot'], 'address': host['data_mac'], 'mtu': '1500',
                 'speed': '25000', 'carrier': '1', 'rx_packets': '3'}
        script = compile(driver.HOST_PROBE, 'probe', 'exec')

        def command(argv, *, text):
            if argv[:2] == ('systemctl', 'show'):
                return ''
            self.assertEqual(argv, ('ip', '-j', 'address', 'show', 'dev', dev))
            return json.dumps(interfaces)

        ipv6 = {'family': 'inet6', 'local': 'fe80::1', 'prefixlen': 64}
        cases = [([{'ifname': dev, 'addr_info': []}], True),
                 ([{'ifname': dev, 'addr_info': [ipv6]}], True),
                 ([], False), ([{'ifname': 'other0'}], False)]
        with (patch.object(sys, 'argv', args), patch.object(subprocess, 'check_output', side_effect=command),
              patch.object(Path, 'read_text', lambda path: files[path.name]),
              patch.object(Path, 'glob', return_value=[]), patch.object(Path, 'is_file', return_value=True),
              patch.object(Path, 'resolve', return_value=Path(host['bdf'])),
              patch.object(Path, 'iterdir', return_value=[Path('rx_packets')])):
            for interfaces, present in cases:
                with self.subTest(interfaces=interfaces), redirect_stdout(StringIO()) as out:
                    if present:
                        exec(script, {})
                        report = json.loads(out.getvalue())
                        self.assertEqual(report['addresses'], [])
                        self.assertEqual(report['route'], [])
                    else:
                        with self.assertRaisesRegex(SystemExit, 'missing or mismatched data interface'):
                            exec(script, {})

    def test_frozen_input_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hosts, identity, stage = driver.initialize(root)
            hashes = driver.hashes_by_role(hosts, identity, stage)
            self.assertEqual(hashes['server'][driver.ORIGINAL + '/bench/echo-server'],
                             identity['original_elfs']['bench/echo-server'])
            library = HOSTS['client']['root'] + '/sharded/libshard.so'
            self.assertEqual(hashes['client'][library], stage['library'])
            (root / 'client-stage.json').write_text('{}')
            with self.assertRaisesRegex(ValueError, 'digest mismatch'):
                driver.campaign_inputs(root)

    def test_driver_digest_blocks_replay_and_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            driver.initialize(root)
            path = root / 'inputs.json'
            receipt = driver.load(path)
            receipt['sources']['max_throughput.py'] = '0' * 64
            path.write_text(json.dumps(receipt))
            with (patch.object(driver.time, 'time', return_value=driver.LAUNCH_AT - 600),
                  patch.object(driver, 'replay', side_effect=AssertionError('unexpected replay')),
                  patch.object(driver, 'phase_helpers', side_effect=AssertionError('unexpected phase'))):
                for action in (driver.run, driver.analyze):
                    with self.subTest(action=action.__name__):
                        with self.assertRaisesRegex(ValueError, r'max_throughput\.py differs from campaign input'):
                            action(root, 4096)


class Deployment(unittest.TestCase):
    def test_deployment_after_phase_import_in_fresh_interpreter(self):
        with tempfile.TemporaryDirectory() as tmp:
            # The managed snapshot omits follow-up helpers. Reproduce their
            # import paths and the burst stage module without any host actions.
            for name in ('junction/configs.py', 'burst/stack_period.py', 'burst/stage.py'):
                path = Path(tmp) / 'follow-up' / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('# Offline stand-in\n')
            child = subprocess.run([sys.executable, '-B', '-c', """
import json
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, sys.argv[1])
import run_case

stage = json.loads((run_case.e / 'sharded/client-stage.json').read_text())
with patch.object(run_case, 'get', return_value=json.dumps(stage['firmware'])) as firmware:
    import max_throughput as driver
from check_max_throughput import CONTEXT, deployment_get

driver.REPO = Path(sys.argv[2]).resolve()
driver.phase_helpers()
assert sys.path.index(str(driver.REPO / 'follow-up/burst')) < sys.path.index(sys.argv[1])
root = driver.REPO / 'campaign'
hosts, identity, stage = driver.initialize(root)
with (patch.object(run_case, 'get', side_effect=deployment_get(hosts, identity, stage)),
      patch.object(run_case.subprocess, 'check_output', side_effect=AssertionError('unexpected SSH'))):
    assert driver.check_deployment(hosts, identity, stage, root) == CONTEXT
firmware.assert_called_once()
role, argv = firmware.call_args.args
assert role == 'client' and argv[:3] == ['sudo', '-n', 'python3']
""", str(Path(__file__).resolve().parent), tmp], capture_output=True, text=True, timeout=10)
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)

    def test_staged_server_hash_drift_blocks_phase_entry(self):
        for name, digest in STAGED_SERVER.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                hosts, identity, stage = driver.initialize(root)
                configs = Mock()
                configs.phase.side_effect = AssertionError('unexpected phase entry')
                with (patch.object(driver.time, 'time', return_value=driver.LAUNCH_AT - 600),
                      patch.object(driver, 'phase_helpers', return_value=(configs, Mock())),
                      patch.object(driver, 'probe', return_value=snapshots('linux')),
                      patch.object(run_case, 'get', side_effect=deployment_get(hosts, identity, stage, name)),
                      patch('stage.get', side_effect=AssertionError('unexpected firmware probe'))):
                    with self.assertRaisesRegex(ValueError, 'server: frozen deployed hash mismatch'):
                        driver.run(root, 4096)
                configs.phase.assert_not_called()
                receipt = driver.load(next(root.glob('deployment-*.json')))
                remote = f"{hosts['server']['root']}/{name}"
                self.assertEqual(receipt['expected'][remote], digest)
                self.assertEqual(receipt['actual'][remote], '0' * 64)

    def test_rollback_requires_phase_entry_and_pair_idleness(self):
        for blocked_at in ('entry', 'rollback', None):
            with self.subTest(blocked_at=blocked_at), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / 'current-scheduler.json').write_text(json.dumps(SCHEDULER))
                occupied = RuntimeError('another campaign owns the pair')

                @contextmanager
                def phase(_):
                    if blocked_at == 'entry':
                        raise occupied
                    yield

                configs, stack = Mock(), Mock()
                configs.phase.side_effect = phase
                stack.transition.side_effect = occupied if blocked_at == 'rollback' else None
                stack.period.side_effect = lambda name: nullcontext()
                outcome = self.assertRaisesRegex(RuntimeError, str(occupied)) if blocked_at else nullcontext()
                with (patch.object(run_case, 'ops', root),
                      patch.object(driver.time, 'time', return_value=driver.LAUNCH_AT - 600),
                      patch.object(driver, 'phase_helpers', return_value=(configs, stack)),
                      patch.object(driver, 'probe', return_value=snapshots('linux')),
                      patch.object(driver, 'check_deployment', return_value=CONTEXT),
                      patch.object(driver, 'execute_phase') as execute, outcome):
                    driver.run(root, 4096)
                expected = [call.phase('fast10')]
                if blocked_at == 'entry':
                    execute.assert_not_called()
                    stack.guard_phase.assert_not_called()
                else:
                    execute.assert_called_once()
                    stack.transition.assert_called_once_with('linux')
                if blocked_at == 'entry':
                    stack.transition.assert_not_called()
                self.assertEqual(configs.mock_calls, expected)


    def test_incomplete_two_host_seal_defers_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'current-scheduler.json').write_text(json.dumps(SCHEDULER))
            configs, stack = Mock(), Mock()
            configs.phase.side_effect = lambda mode: nullcontext()
            stack.period.side_effect = lambda mode: nullcontext()
            def interrupted(*args):
                # Same path as an interrupted launch with a lost second seal.
                folder = root / 'interrupted'
                folder.mkdir()
                trial = {'mode': 'direct'}
                def receipt(role, *args):
                    if role == 'client': raise ValueError('lost seal probe')
                    return {'exists': False, 'unit_empty': True}
                with patch.object(driver, 'remote_receipt', side_effect=receipt):
                    driver.close(folder, trial, HOSTS, root / 'client-stage.json', False)
            with (patch.object(run_case, 'ops', root),
                  patch.object(driver.time, 'time', return_value=driver.LAUNCH_AT - 600),
                  patch.object(driver, 'phase_helpers', return_value=(configs, stack)),
                  patch.object(driver, 'probe', return_value=snapshots('linux')),
                  patch.object(driver, 'check_deployment', return_value=CONTEXT),
                  patch.object(driver, 'execute_phase', side_effect=interrupted),
                  self.assertRaisesRegex(ValueError, 'capture still pending')):
                driver.run(root, 4096)
            configs.lifecycle.assert_not_called()
            stack.guard_phase.assert_not_called()
            stack.transition.assert_not_called()
            self.assertFalse((root / 'interrupted/closed.json').exists())


def raw_fixture(copy, stage, trial):
    raw, obs = copy / 'client/raw', copy / 'server/server'
    raw.mkdir(parents=True)
    obs.mkdir(parents=True)
    report = {'mode': 'direct', 'warmup_completed': 16, 'measured_completed': 40, 'errors': 0,
              'cpu_start_ns': 1000, 'cpu_end_ns': 41000}
    (obs / 'server.log').write_text('directpath enabled\nselected queue steering mode\n0000:41:00.0\n'
                                     f'LISTENING {trial["port"]}\n' + json.dumps(report) + '\n')
    driver.once(obs / 'host.json', {'complete': True, 'errors': [], 'runtime_cpu_ns': 80000,
                                    'iokernel_cpu_ns': 120000})
    phases = []
    places = [{'cpu': cpu, 'affinity': [cpu]} for cpu in range(2, 10)]
    for phase_id, (name, count) in enumerate((('warmup', 16), ('measure', 40)), start=1):
        epoch = phase_id * 10_000_000_000
        shards = []
        for k, place in enumerate(places):
            path = raw / f'{name}-{k}.rows'
            rows = []
            for index in range(k, count, 8):
                release = epoch + index * 1_000_000_000 // 8
                rows.append(struct.pack('<QQQII', release, release + 500, release + 1000, 64, 1))
            blob = b''.join(rows)
            path.write_bytes(blob)
            shards.append(dict(file=path.name, sha256=hashlib.sha256(blob).hexdigest(),
                               shard_id=k, result=0, malformed_ok_rows=0, placement_before=place,
                               placement_after=place, engine_stats={'start_ns': epoch,
                                   'elapsed_ns': (count - 8 + k) * 1_000_000_000 // 8 + 1000}))
        phases.append(dict(name=name, count=count, epoch_ns=epoch, shards=shards))
    driver.once(raw / 'metadata.json', dict(generator='sharded-spin-poll',
        config={'rate': 8, 'size': 64, 'registered': 256, 'active': 64},
        environment={'platform': 'linux', 'socketpair_fixture': False},
        complete=True, errors=[], control_complete=True, workers=[{'startup_placement': p} for p in places],
        phases=phases, hashes={'library_sha256': stage['library'], 'producer_sha256': stage['client.py'],
                              'fast_client_sha256': stage['fast_client.py'], 'echo_client_sha256': stage['echo_client.py']}))


class Evidence(unittest.TestCase):
    def test_remote_archive_local_and_original_row_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, _, stage = driver.initialize(root)
            folder = root / 'fixture'
            copy = folder / 'capture-fixture'
            copy.mkdir(parents=True)
            trial = dict(ident='fixture', mode='direct', port=41601, size=64, rate=8, rep=1, sequence=1,
                         warmup=16, count=40, started=1, remote={}, source_sha256={}, scheduler=SCHEDULER,
                         unit='fixture.service')
            raw_fixture(copy, stage, trial)
            os.link(root / 'client-stage.json', folder / 'client-stage.json')
            for name in ('before', 'after'):
                driver.once(folder / (name + '.json'), snapshots('junction'))
            archives = {}
            for role in driver.ROLES:
                driver.once(copy / role / '.launch.json', {
                    'time': driver.LAUNCH_AT - 200, 'boot': driver.BOOTS[role],
                    'cgroup': '0::/system.slice/fixture.service'})
                (copy / role / '.sealed').touch()
                archive = copy / (role + '.tar.gz')
                with tarfile.open(archive, 'w:gz') as bundle:
                    bundle.add(copy / role, '.')
                archives[role] = hashlib.sha256(archive.read_bytes()).hexdigest()
                manifest = {str(path.relative_to(copy / role)): hashlib.sha256(path.read_bytes()).hexdigest()
                            for path in (copy / role).rglob('*') if path.is_file()}
                driver.once(copy / (role + '-remote-sha256.json'), manifest)
            driver.once(copy / 'trial.json', {**trial, 'client_exit': 0, 'server_exit': 0, 'mirrors': archives})
            driver.once(folder / 'closed.json', {'capture': copy.name, 'finished': 10, 'mirrors': archives,
                                                 'sealed': {role: {'exists': True, 'unit_empty': True} for role in driver.ROLES}})
            row = driver.replay_trial(folder, trial, HOSTS)
            self.assertTrue(row['valid'] and row['sustainable'] and row['network_clean'])
            self.assertEqual(row['p99_us'], 1)
            self.assertAlmostEqual(row['achieved'], 8.2051, places=3)
            self.assertEqual([row[key] for key in ('guest_cpu_us', 'runtime_cpu_us', 'iokernel_cpu_us')],
                             [1, 2, 3])
            for role in driver.ROLES:
                closed = folder / 'closed.json'
                original = closed.read_bytes()
                incomplete = json.loads(original)
                del incomplete['sealed'][role]['unit_empty']
                closed.write_text(json.dumps(incomplete))
                with self.assertRaisesRegex(ValueError, 'unit seal'):
                    driver.replay_trial(folder, trial, HOSTS)
                closed.write_bytes(original)
                manifest = copy / (role + '-remote-sha256.json')
                saved = manifest.read_bytes()
                files = json.loads(saved)
                del files['.sealed']
                manifest.write_text(json.dumps(files))
                with self.assertRaisesRegex(ValueError, 'seal marker'):
                    driver.replay_trial(folder, trial, HOSTS)
                manifest.write_bytes(saved)
            (copy / 'client/raw/warmup-0.rows').write_bytes(b'tampered')
            with self.assertRaisesRegex(ValueError, 'raw digest mismatch'):
                driver.replay_trial(folder, trial, HOSTS)

    def test_closed_and_pending_recovery_uses_no_new_workload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            driver.initialize(root)
            case = driver.Case('direct', 64, 192000, 1)
            trial = driver.start_record(root, case, 1, HOSTS, SCHEDULER, CONTEXT)
            self.assertEqual(driver.analyze(root, 64)['pending']['intent'], trial)
            with (patch.object(driver.time, 'time', return_value=driver.LAUNCH_AT),
                  patch.object(driver, 'remote_receipt', return_value={'exists': False, 'unit_empty': True}) as seal,
                  patch.object(driver, 'phase_helpers', side_effect=AssertionError('unexpected phase')),
                  patch.object(run_case, 'mirror', side_effect=AssertionError('unexpected mirror')),
                  patch.object(driver, 'run_workload', side_effect=AssertionError('attempt rerun'))):
                seal.side_effect = [seal.return_value, OSError('remote unavailable')]
                with self.assertRaisesRegex(ValueError, 'capture still pending'):
                    driver.run(root, 64)
                pending = driver.analyze(root, 64)['pending']
                self.assertEqual(pending['intent'], trial)
                self.assertEqual(len(pending['captures']), 1)
                seal.side_effect = None
                report = driver.run(root, 64)
                again = driver.run(root, 64)
                self.assertEqual(seal.call_count, 4)
            self.assertEqual(report, again)
            self.assertIsNone(report['pending'])
            self.assertFalse(report['attempts'][0]['valid'])
            self.assertEqual(report['next'], 'native-s64-r192000-b1')
            self.assertEqual(report['attempts'], driver.analyze(root, 64)['attempts'])


if __name__ == '__main__':
    unittest.main()

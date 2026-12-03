"""Local checks for the separate 16 MiB generator and frozen replay rules."""

import copy
import ctypes
import json
from pathlib import Path
import runpy
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True

import deeper_capacity as study
import port_counters as ports
import read_case


NS = 1_000_000_000
LAUNCH_TIME = study.base.LAUNCH_AT - 600


class StudyChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files, cls.expected = study.generator()
        cls.hosts = study.base.run_case.hosts
        cls.identity = study.base.load(study.base.FROZEN['identity-final.json'])
        cls.vanilla = study.base.load(study.base.FROZEN['client-stage.json'])
        cls.context = {role: dict(uid=1000, cwd='/users/jahnke') for role in study.base.ROLES}
        host = cls.hosts['client']
        cls.build = dict(boot=host['boot'], library='a' * 64, compiled_cap=study.CAP,
                         library_build=cls.expected)
        cls.stage = study.stage_fields(host, cls.files, cls.build,
                                       study.digest(study.canonical(cls.build)), cls.vanilla)
        cls.auditors = study.private_auditors()

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='check-deeper-capacity-')
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.placement = self.tmp / f'client-placement-{int((LAUNCH_TIME-10)*NS)}-00112233.json'
        self.write(self.placement, dict(firmware=self.stage['firmware'], topology=self.stage['placement']))

    def write(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(study.canonical(data))

    def test_variants_and_real_compiled_cap(self):
        for name, data in self.files.items():
            target = self.tmp / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        original_c = study.REPO / 'benchmark/phase_engine.c'
        original_echo = study.REPO / 'benchmark/echo_client.py'
        self.assertEqual(study.base.sha(original_c), self.vanilla['phase_engine.c'])
        self.assertEqual(study.base.sha(original_echo), self.vanilla['echo_client.py'])
        self.assertIn(study.C_LIMIT, original_c.read_text())
        self.assertIn('MAX_OUTSTANDING_BYTES = 1 << 20', original_echo.read_text())
        self.assertEqual(runpy.run_path(str(self.tmp / 'bench/echo_client.py'))['MAX_OUTSTANDING_BYTES'],
                         study.CAP)
        self.assertEqual(self.files['bench/fast_client.py'], (study.REPO / 'benchmark/fast_client.py').read_bytes())

        library = self.tmp / study.LIBRARY
        subprocess.run([sys.executable, '-B', str(self.tmp / 'sharded/build_engine.py'),
                        str(self.tmp / 'sharded/source'), str(library)],
                       check=True, timeout=65, capture_output=True, text=True)
        so = ctypes.CDLL(str(library))
        so.wr_shard_outstanding_bytes.restype = ctypes.c_uint32
        so.wr_shard_build_info.restype = ctypes.c_char_p
        self.assertEqual(so.wr_shard_outstanding_bytes(), study.CAP)
        expected = dict(self.expected)
        if sys.platform == 'darwin':
            expected.update(platform='darwin', compiler_flags=expected['compiler_flags'][:5] + ['-dynamiclib'])
        self.assertEqual(json.loads(so.wr_shard_build_info()), expected)
        for name, digest in study.SOURCE_PINS.items():
            self.assertEqual(study.base.sha(study.REPO / name), digest)

    def test_missing_and_mutated_build_receipts(self):
        sidecar = self.tmp / 'sidecar.json'

        def validate(record=self.stage):
            study.validate_stage(record, sidecar, self.hosts['client'], self.files,
                                 self.expected, self.vanilla)

        with self.assertRaises(FileNotFoundError):
            validate()
        self.write(sidecar, self.build)
        validate()
        for key, value in [('library', 'b' * 64), ('client.py', 'a' * 64),
                           ('build_sidecar_sha256', 'b' * 64),
                           ('prefix', self.hosts['client']['root'] + '/sharded')]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate({**self.stage, key: value})
        for key, value in [('compiled_cap', 1 << 20), ('library', self.vanilla['library']),
                           ('library_build', {**self.expected, 'phase_engine.c': 'b' * 64})]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.write(sidecar, {**self.build, key: value})
                validate()

    def test_plan_and_argv_are_frozen(self):
        cases = list(study.schedule())
        self.assertEqual(len(cases), 27)
        self.assertEqual(sorted(c.port for c in cases), list(range(42501, 42528)))
        self.assertEqual([c.rate for c in cases[:9]], [540000, 520000, 500000, 500000, 520000,
                                                      540000, 540000, 520000, 500000])
        self.assertEqual([(c.mode, c.rate) for c in cases[15:17]],
                         [('native', 432000), ('direct', 432000)])
        for seq, case in enumerate(cases, 1):
            record = self.intent(case, seq)
            study.check_intent(case, seq, record, self.hosts, self.identity, self.stage, self.tmp)
            stage = self.stage['prefix']
            self.assertIn(stage + '/sharded/client.py', record['client_argv'])
            self.assertIn(stage + '/bench', record['client_argv'])
            self.assertEqual(record['count'], 5 * case.rate)
            self.assertEqual(record['warmup'], 2 * case.rate)
            self.assertTrue(record['unit'].startswith('junction-echo-max-'))
            original = study.base.commands(case, self.hosts, record['remote'],
                                           99 if case.mode != 'linux' else None, 1000)
            self.assertEqual(original['server'], record['server_argv'])
            self.assertEqual(set(record['deployment_sha256']['client']), {
                stage + '/' + p for p in (*self.files, study.LIBRARY, study.SIDECAR)})
            self.assertTrue(all('/echo-deeper-generator/' not in path
                                for path in record['deployment_sha256']['server']))
            if case.mode == 'linux':
                self.assertEqual(len(record['deployment_sha256']['server']), 1)
            damaged = {**record, 'client_argv': original['client']}
            with self.assertRaises(ValueError):
                study.check_intent(case, seq, damaged, self.hosts, self.identity, self.stage, self.tmp)
        with self.assertRaises(ValueError):
            self.intent(cases[0], started=study.base.LAUNCH_AT)
        self.assertNotEqual(study.prefix(self.hosts['client'], self.files), study.prefix(
            self.hosts['client'], {**self.files, 'bench/fast_client.py': b'changed'}))

    def intent(self, case, seq=1, started=LAUNCH_TIME):
        scheduler = (None if case.mode == 'linux' else
                     dict(pid=99, boot=self.hosts['server']['boot'], start_ticks=42))
        return study.trial_record(case, seq, self.hosts, self.identity, self.stage,
                                  self.context, scheduler, 'a' * 32, started, self.tmp)

    def small_trial(self, *, delay=0, ring=False):
        case = study.Case('direct', 4096, 8, 1)
        trial = self.intent(case)
        folder = self.tmp / case.ident
        capture = folder / ('capture-' + 'f' * 32)
        raw = capture / 'client/raw'
        self.write(folder / 'client-stage.json', self.stage)
        self.write(capture / 'trial.json', {**trial, 'client_exit': int(ring), 'server_exit': 0})
        config = dict(host='10.10.1.1', port=case.port, size=4096, rate=8, registered=256,
                      active=64, warmup=16, count=40, shards=8, cpus=list(range(2, 10)),
                      drain_seconds=4, drain_ns=4 * NS, max_outstanding_bytes_per_connection=study.CAP,
                      bench_dir=self.stage['prefix'] + '/bench',
                      output=trial['remote']['client'] + '/raw',
                      library=self.stage['prefix'] + '/' + study.LIBRARY)
        hashes = {key + '_sha256': self.stage[value] for key, value in (
            ('library', 'library'), ('producer', 'client.py'),
            ('fast_client', 'fast_client.py'), ('echo_client', 'echo_client.py'))}
        meta = dict(generator='sharded-spin-poll', config=config, complete=not ring,
                    control_complete=not ring, errors=['warmup: overload'] if ring else [],
                    environment=dict(platform='linux', socketpair_fixture=False), phases=[],
                    hashes={**hashes, 'library_build': self.expected}, workers=[])
        for name, epoch, count, latency in [('warmup', NS, 16, 0), ('measure', 4 * NS, 40, delay)]:
            phase = dict(name=name, epoch_ns=epoch, count=count, shards=[],
                         deadline_ns=epoch + (count - 1) * NS // 8 + 4 * NS)
            meta['phases'].append(phase)
            for k in range(8):
                cpu = dict(cpu=k + 2, affinity=[k + 2])
                if name == 'warmup':
                    meta['workers'].append(dict(startup_placement=cpu))
                row_status = 2 if ring and name == 'warmup' and k == 0 else 1
                slots = list(range(k, count, 8))
                data = b''.join(struct.pack('<QQQII', when, when, when + latency, 4096, row_status)
                                for when in (epoch + i * NS // 8 for i in slots))
                filename = f'{name}-shard-{k}.bin'
                (raw / filename).parent.mkdir(parents=True, exist_ok=True)
                (raw / filename).write_bytes(data)
                phase['shards'].append(dict(file=filename, sha256=study.digest(data),
                    shard_id=k, result=int(row_status == 2), malformed_ok_rows=0,
                    placement_before=cpu, placement_after=cpu, status_counts={
                        'overload' if row_status == 2 else 'ok': len(slots)},
                    engine_stats=dict(start_ns=epoch, elapsed_ns=slots[-1] * NS // 8 + latency,
                                      high_water=1, error_status=2 if row_status == 2 else 0)))
        self.write(raw / 'metadata.json', meta)
        server = capture / 'server/server'
        self.write(server / 'host.json', dict(complete=True, errors=[], runtime_cpu_ns=1, iokernel_cpu_ns=2))
        summary = dict(mode='direct', warmup_completed=16, measured_completed=40, errors=0,
                       cpu_start_ns=0, cpu_end_ns=1)
        (server / 'server.log').write_text(
            f'directpath enabled\nselected queue steering mode\n0000:41:00.0\nLISTENING {case.port}\n'
            + json.dumps(summary, separators=(',', ':')) + '\n')
        return case, trial, capture, meta

    @patch.object(study, 'RATES', (8, 16, 24))
    def test_actual_reader_enforces_raw_stage_and_reports_bins(self):
        _, _, capture, meta = self.small_trial(delay=3 * NS)
        read = self.auditors['read']
        row = read(capture)
        self.assertTrue(row['valid'])
        self.assertEqual(row['completed_by_second'], [0, 0, 0, 8, 8])
        self.assertTrue(study.base.adverse({**row, 'network_clean': True}))
        path = capture / 'client/raw/metadata.json'
        for field, value in [('max_outstanding_bytes_per_connection', 1 << 20),
                             ('bench_dir', '/original/bench'),
                             ('library', '/original/libshard.so')]:
            altered = copy.deepcopy(meta)
            altered['config'][field] = value
            self.write(path, altered)
            with self.subTest(field=field), self.assertRaises(ValueError):
                read(capture)
        altered = copy.deepcopy(meta)
        del altered['config']['max_outstanding_bytes_per_connection']
        self.write(path, altered)
        with self.assertRaises(KeyError):
            read(capture)
        altered = copy.deepcopy(meta)
        altered['hashes']['library_build']['phase_engine.c'] = self.vanilla['phase_engine.c']
        self.write(path, altered)
        with self.assertRaises(ValueError):
            read(capture)
        self.write(path, meta)
        self.write(capture.parent / 'client-stage.json', {**self.stage, 'boot': 'unrelated'})
        with self.assertRaises(ValueError):
            read(capture)

        # The original reader still accepts an original-stage receipt and original cap.
        vanilla = copy.deepcopy(meta)
        vanilla['config']['max_outstanding_bytes_per_connection'] = 1 << 20
        for key, name in [('library', 'library'), ('producer', 'client.py'),
                          ('fast_client', 'fast_client.py'), ('echo_client', 'echo_client.py')]:
            vanilla['hashes'][key + '_sha256'] = self.vanilla[name]
        self.write(capture.parent / 'client-stage.json', self.vanilla)
        self.write(path, vanilla)
        self.assertTrue(read_case.read(capture)['valid'])
        with self.assertRaises(ValueError):
            read(capture)

    def seal_fixture(self, trial, capture, *, client_exit=0):
        folder = capture.parent
        self.write(folder / 'intent.json', trial)
        self.write(folder / 'server-exit.json', 0)
        self.write(folder / 'client-exit.json', client_exit)
        mirrors = {}
        for role in study.base.ROLES:
            role_path = capture / role
            (role_path / '.sealed').touch()
            self.write(role_path / '.launch.json', self.launch_fixture(role, trial))
            archive = capture / (role + '.tar.gz')
            with tarfile.open(archive, 'w:gz') as packed:
                packed.add(role_path, arcname='.')
            mirrors[role] = study.base.sha(archive)
            self.write(capture / (role + '-remote-sha256.json'), self.auditors['inventory'](archive))
        self.write(capture / 'trial.json', {**trial, 'client_exit': client_exit, 'server_exit': 0,
                                           'mirrors': mirrors})
        self.write(folder / 'closed.json', dict(capture=capture.name, mirrors=mirrors,
                   finished=LAUNCH_TIME + 40,
                   sealed={role: dict(unit_empty=True, exists=True) for role in study.base.ROLES}))

    def replay_fixture(self, case, capture):
        return study.replay_case(capture.parent, case, 1, self.hosts, self.identity,
                                 self.stage, self.auditors)

    @patch.object(study, 'RATES', (8, 16, 24))
    def test_warmup_ring_is_replayed_from_sealed_raw(self):
        case, trial, capture, _ = self.small_trial(ring=True)
        self.seal_fixture(trial, capture, client_exit=1)

        row = self.replay_fixture(case, capture)
        self.assertEqual(row['status'], 'warmup_ring_overflow', row)
        self.assertEqual(row['ring_overflow_shards'], {'warmup': [0], 'measure': []})
        self.assertFalse(row['valid'])
        self.assertNotIn('p99_us', row)
        self.assertIsNone(study.endpoints([row])['direct']['upper'])
        (capture / 'client/raw/warmup-shard-0.bin').write_bytes(b'wrong')
        self.assertEqual(self.replay_fixture(case, capture)['status'], 'evidence_failed')

    def launch_fixture(self, role, trial):
        return dict(boot=self.hosts[role]['boot'], time=LAUNCH_TIME + (1 if role=='server' else 2),
                    cgroup='0::/system.slice/' + trial['unit'], files=trial['deployment_sha256'][role],
                    monotonic_ns=104 * NS if role == 'server' else NS // 2)

    def server_seal_fixture(self, trial):
        return dict(unit_empty=True, exists=True, boot=self.hosts['server']['boot'],
                    unit=trial['unit'], monotonic_ns=113 * NS)

    def port_fixture(self, role, after):
        pin = ports._pin(self.hosts[role])
        ethtool = dict.fromkeys(ports._ETHTOOL_COUNTERS, 0)
        for direction in ('rx', 'tx'):
            ethtool[f'{direction}_bytes_phy'] = 409600 if after else 0
            ethtool[f'{direction}_packets_phy'] = 100 if after else 0
        offset = 100 * NS if role == 'server' else 0
        return dict(identity={**pin, 'ifindex': 3, 'speed_mbps': 25000, 'carrier_changes': 0,
                              'device_path': '/sys/devices/pci0000:40/0000:41:00.0',
                              'device_link': '../..'}, commands=ports._commands(pin['interface']),
                    start_ns=offset + (14 * NS if after else NS // 8),
                    end_ns=offset + (15 * NS if after else NS // 4),
                    ethtool=ethtool, netdev=dict.fromkeys(ports._NETDEV_COUNTERS, 0))

    def physical_fixture(self, folder, trial):
        for name in ('before', 'after'):
            self.write(folder / (name + '.json'),
                       {role: dict(time=LAUNCH_TIME + (30 if name=='after' else -2), counters={'rx_errors': 0}) for role in study.base.ROLES})
            self.write(folder / f'ports-{name}.json',
                       {role: self.port_fixture(role, name == 'after') for role in study.base.ROLES})
        self.write(folder / 'server-seal.json', self.server_seal_fixture(trial))
        if not (folder/'closed.json').exists():
            self.write(folder/'closed.json', dict(finished=LAUNCH_TIME+40))

    @patch.object(study, 'RATES', (8, 16, 24))
    @patch.object(study.base, 'check_probe')
    def test_physical_loss_or_launch_gap_blocks_clean_evidence(self, _probe):
        folder = self.tmp
        trial = self.intent(study.Case('direct', 4096, 8, 1))
        launches = {role: self.launch_fixture(role, trial) for role in study.base.ROLES}
        self.physical_fixture(folder, trial)
        self.assertTrue(study.physical_status(folder, self.hosts, trial, launches)['physical_clean'])
        after = study.base.load(folder / 'ports-after.json')
        after['client']['ethtool']['rx_crc_errors_phy'] += 1
        self.write(folder / 'ports-after.json', after)
        self.assertFalse(study.physical_status(folder, self.hosts, trial, launches)['physical_clean'])
        after['client']['ethtool']['rx_crc_errors_phy'] = 0
        self.write(folder / 'ports-after.json', after)
        launches['server']['monotonic_ns'] = 116 * NS
        self.assertFalse(study.physical_status(folder, self.hosts, trial, launches)['physical_clean'])

    @patch.object(study, 'RATES', (8, 16, 24))
    @patch.object(study.base, 'check_probe')
    def test_unbound_placement_and_out_of_window_probe(self, _probe):
        case, trial, capture, _ = self.small_trial()
        self.seal_fixture(trial, capture)
        self.physical_fixture(capture.parent, trial)
        self.assertEqual(self.replay_fixture(case,capture)['status'], 'sustained')
        orig = self.placement.read_bytes()
        self.placement.unlink()
        self.assertEqual(self.replay_fixture(case,capture)['status'], 'evidence_failed')
        self.write(self.placement, dict(firmware='other', topology=self.stage['placement']))
        self.assertEqual(self.replay_fixture(case,capture)['status'], 'evidence_failed')
        self.placement.write_bytes(orig)
        path=capture.parent/'after.json'
        snap=study.base.load(path)
        snap['server']['time']=LAUNCH_TIME-1
        self.write(path,snap)
        self.assertEqual(self.replay_fixture(case,capture)['status'], 'network_evidence')

    @patch.object(study, 'RATES', (8, 16, 24))
    @patch.object(study.base, 'check_probe')
    def test_extracted_server_files_without_a_mirror_are_diagnostic(self, _probe):
        for delay, qualified in [(0, 'sustained'), (3 * NS, 'measured_adverse')]:
            with self.subTest(qualified=qualified):
                case, trial, capture, _ = self.small_trial(delay=delay)
                self.seal_fixture(trial, capture)
                self.physical_fixture(capture.parent, trial)
                self.assertEqual(self.replay_fixture(case, capture)['status'], qualified)

                closed_path = capture.parent / 'closed.json'
                closed = study.base.load(closed_path)
                closed['sealed']['server']['exists'] = False
                del closed['mirrors']['server']
                self.write(closed_path, closed)
                receipt = study.base.load(capture / 'trial.json')
                self.write(capture / 'trial.json', {**receipt, 'mirrors': closed['mirrors']})
                (capture / 'server.tar.gz').unlink()
                for path in ('.launch.json', 'server/host.json', 'server/server.log'):
                    self.assertTrue((capture / 'server' / path).is_file())

                row = self.replay_fixture(case, capture)
                self.assertEqual(row['status'], 'partial_capture', row)
                self.assertEqual(row['missing_mirrors'], ['server'])
                self.assertEqual(row['mirrors'], closed['mirrors'])
                self.assertFalse(row['valid'])
                self.assertNotIn('p99_us', row)

    @patch.object(study, 'RATES', (8, 16, 24))
    @patch.object(study.base, 'check_probe')
    def test_server_snapshot_must_follow_the_unit_empty_witness(self, _probe):
        for delay, qualified in [(0, 'sustained'), (3 * NS, 'measured_adverse')]:
            with self.subTest(qualified=qualified):
                case, trial, capture, _ = self.small_trial(delay=delay)
                self.seal_fixture(trial, capture)
                folder = capture.parent
                self.physical_fixture(folder, trial)
                self.assertEqual(self.replay_fixture(case, capture)['status'], qualified)

                seal_path = folder / 'server-seal.json'
                seal = study.base.load(seal_path)
                self.write(seal_path, {**seal, 'boot': self.hosts['client']['boot']})
                self.assertEqual(self.replay_fixture(case, capture)['status'], 'network_evidence')
                seal_path.unlink()
                self.assertEqual(self.replay_fixture(case, capture)['status'], 'network_evidence')
                self.write(seal_path, seal)

                after_path = folder / 'ports-after.json'
                after = study.base.load(after_path)
                after['server'].update(start_ns=105 * NS, end_ns=106 * NS)
                self.write(after_path, after)
                row = self.replay_fixture(case, capture)
                self.assertEqual(row['status'], 'network_evidence', row)
                self.assertFalse(row['physical_clean'])
                roles = row['physical']['roles']
                self.assertTrue(roles['client']['measure_bracketed'])
                self.assertTrue(roles['client']['clean'])
                self.assertTrue(roles['server']['launch_bracketed'])
                self.assertTrue(roles['server']['positive_packets'])
                self.assertFalse(roles['server']['seal_bracketed'])

    @patch.object(study, 'RATES', (8, 16, 24))
    @patch.object(study.base, 'capture')
    @patch.object(study.base, 'probe', return_value={})
    @patch.object(study.refined, 'collect_ports')
    @patch.object(study.base.run_case, 'get')
    def test_capture_retry_preserves_the_server_seal_for_the_snapshot(self, get, collect, _probe, mirror):
        trial = self.intent(study.Case('direct', 4096, 8, 1))
        folder = self.tmp / 'run'
        self.write(self.tmp / 'client-stage.json', self.stage)
        folder.mkdir()
        seal_path = folder / 'server-seal.json'
        first = self.server_seal_fixture(trial)
        later = {**first, 'monotonic_ns': 200 * NS}
        client = dict(unit_empty=True, exists=True, boot=self.hosts['client']['boot'],
                      unit=trial['unit'], monotonic_ns=13 * NS)
        get.side_effect = [json.dumps(seal) for seal in (first, client, later, client)]

        def collect_after(_hosts):
            self.assertEqual(study.base.load(seal_path), first)
            return {role: self.port_fixture(role, True) for role in study.base.ROLES}

        collect.side_effect = collect_after
        mirror.side_effect = [OSError('archive transfer interrupted'), (folder / 'capture-retry', {})]
        with self.assertRaisesRegex(OSError, 'archive transfer interrupted'):
            study.close_trial(self.tmp, folder, trial, self.hosts, same_window=True)
        study.close_trial(self.tmp, folder, trial, self.hosts, same_window=False)
        collect.assert_called_once_with(self.hosts)
        self.assertEqual(study.base.load(seal_path), first)
        self.assertEqual(study.base.load(folder / 'closed.json')['sealed']['server'], later)

    def test_endpoints_and_reserve_are_independent(self):
        rows = []
        for case in study.schedule():
            status = 'sustained'
            if case.mode in study.base.ARMS and case.rate > 400000:
                status = 'measured_adverse'
            if case.mode == 'native' and case.rate == 416000:
                status = 'warmup_ring_overflow'
            if case.mode == 'linux' and case.rate == 540000 and case.rep == 1:
                status = 'client_pacing'
            rows.append(dict(mode=case.mode, rate=case.rate, rep=case.rep, status=status))
        arms = study.endpoints(rows)
        self.assertEqual((arms['direct']['lower'], arms['direct']['upper']), (400000, 416000))
        self.assertEqual((arms['native']['lower'], arms['native']['upper']), (400000, None))
        for row in rows:
            if row['mode'] == 'linux' and row['rate'] == 540000:
                row['status'] = 'sustained'
        self.assertEqual(study.endpoints(rows)['native']['upper'], 432000)
        for row in rows:
            if row['mode'] == 'native' and row['rate'] == 400000 and row['rep'] == 3:
                row['status'] = 'network_evidence'
        self.assertIsNone(study.endpoints(rows)['native']['upper'])

    def test_stable_offline_summary_has_all_cells(self):
        root = self.tmp / 'campaign'
        study.campaign_inputs(root, self.files, initialize=True)
        self.write(root / 'generator' / study.SIDECAR, self.build)
        self.write(root / 'client-stage.json', self.stage)
        with patch.object(study.base.run_case, 'get', side_effect=AssertionError('offline replay')):
            output = study.replay(root, self.files, self.expected)
            self.assertEqual(output, study.replay(root, self.files, self.expected))
        summary = study.base.load(output / 'summary.json')
        self.assertEqual(summary['status_counts'], {'unstarted': 27})
        self.assertEqual(len((output / 'summary.csv').read_text().splitlines()), 28)
        self.assertEqual(summary['plan']['source_sha256'][
            'extensions/sharded/deeper_capacity.py'], study.base.sha(Path(study.__file__)))


if __name__ == '__main__':
    unittest.main(verbosity=2)

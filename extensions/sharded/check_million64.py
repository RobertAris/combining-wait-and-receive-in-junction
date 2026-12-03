"""Offline tests for the checked million-echo adapter and acquisition gate."""

import base64
from contextlib import nullcontext, redirect_stdout
import io
import json
from pathlib import Path
import struct
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.dont_write_bytecode = True

import million64 as million
from check_admitted64 import linux_elf_fixture
import port_counters as ports

study = million.study
base = study.base
NS = 10**9
START = base.LAUNCH_AT - 1800


class MillionChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files, cls.expected = million.generator()
        cls.hosts = base.run_case.hosts
        cls.identity = base.load(base.FROZEN['identity-final.json'])
        cls.vanilla = base.load(base.FROZEN['client-stage.json'])
        cls.auditors = study.private_auditors()
        cls.context = {role: dict(uid=1000, cwd='/users/jahnke') for role in base.ROLES}

    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix='check-million64-'))
        self.root = Path(tmp).resolve() / million.STUDY_NAME
        self.enterContext(patch.object(base.run_case, 'get', side_effect=AssertionError('SSH in offline check')))
        self.enterContext(patch.object(base, 'phase_helpers', side_effect=AssertionError('live helpers called')))

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(study.canonical(value))

    def stage_fixture(self, data=None):
        if data is None:
            receipt = json.dumps(self.expected, sort_keys=True).encode() + b'\0'
            data = linux_elf_fixture(receipt)
        host = self.hosts['client']
        build = dict(boot=host['boot'], library=study.digest(data), compiled_cap=16 << 20,
                     library_build=self.expected)
        stage = study.stage_fields(host, self.files, build, study.digest(study.canonical(build)),
                                   self.vanilla)
        built = dict(build=build, sidecar_sha256=stage['build_sidecar_sha256'],
                     admission=dict(library_sha256=stage['library'], report=million.expected_admission()),
                     library_bytes=base64.b64encode(data).decode())
        return stage, built

    def install_fixture(self):
        study.campaign_inputs(self.root, self.files, initialize=True)
        stage, built = self.stage_fixture()
        self.write(self.root / 'generator' / study.SIDECAR, stage['build'])
        million.parent.archive_staged_build(self.root, self.files, stage, built)
        self.write(self.root / 'client-stage.json', stage)
        return stage, base.sha(self.root / 'staged-plan.json')

    def test_plan_order_scope_and_parent_identity(self):
        plan = million.plan(self.files)
        cases = list(million.schedule())
        self.assertEqual([(c.mode, c.rep) for c in cases],
                         [('linux', 1), ('linux', 2), ('linux', 3), ('direct', 1), ('native', 1),
                          ('native', 2), ('direct', 2), ('direct', 3), ('native', 3)])
        self.assertEqual([(c.size, c.rate) for c in cases], [(64, 1_250_000)] * 3 + [(64, 1_000_000)] * 6)
        self.assertEqual({c.port for c in cases}, set(range(43701, 43710)))
        self.assertEqual([c['id'] for c in plan['cases']], [c.ident for c in cases])
        self.assertEqual(plan['source_sha256']['extensions/sharded/admitted64.py'], million.PARENT_SHA)
        self.assertEqual((plan['queue_cap_bytes'], plan['frames_per_connection']), (16 << 20, 262_144))
        self.assertEqual((plan['launch_at'], plan['stop_at'], plan['finish_target']),
                         (1796300100, 1796301000, 1796299980))
        self.assertEqual((plan['registered'], plan['active'], plan['client_cpus'], plan['server_workers']),
                         (256, 64, '2,3,4,5,6,7,8,9', 1))
        self.assertEqual((plan['warm_seconds'], plan['measure_seconds'], plan['drain_seconds']), (2, 5, 4))
        with patch.object(million, 'PARENT_SHA', '0' * 64), self.assertRaisesRegex(ValueError, 'pinned'):
            million.load_parent()

    def test_real_cli_and_compiled_boundaries(self):
        report = million.parent.preflight(self.hosts, self.files, self.expected)
        for row in report['cases'][:3]:
            self.assertEqual((row['warmup'], row['measure'], row['total']),
                             ([2_500_000, 312_500], [6_250_000, 781_250], 8_750_000))
        for row in report['cases'][3:]:
            self.assertEqual((row['warmup'], row['measure'], row['total']),
                             ([2_000_000, 250_000], [5_000_000, 625_000], 7_000_000))
        self.assertEqual([r['id'] for r in report['cases']], [c.ident for c in million.schedule()])
        self.assertTrue(all(r['cpus'] == list(range(2, 10)) for r in report['cases']))
        self.assertEqual(report['python_rejected'],
                         [[0, 6250001], [2500001, 6250000], [-1, 6250000], [0, -1], [0, 0]])
        self.assertEqual(report['native_rejected'], [[6250001, 1], [6250008, 8], [-1, 1]])

    def test_derivation_and_exact_old_binary_rejects_new_counts(self):
        prior, _, old = million.parent.derive_generator()
        reverted = {name: self.files[name] for name in prior}
        reverted[million.C_PATH] = reverted[million.C_PATH].replace(
            million.C_GUARD.encode(), million.parent.C_ADMITTED.encode())
        reverted[million.FAST_PATH] = reverted[million.FAST_PATH].replace(
            b'MAX_PHASE_REQUESTS = 6_250_000', b'MAX_PHASE_REQUESTS = 4_500_000').replace(
            b'MAX_TOTAL_REQUESTS = 8_750_000', b'MAX_TOTAL_REQUESTS = 6_300_000')
        for name in (million.BUILDER_PATH, million.CLIENT_PATH):
            for key in ('phase_engine.c', 'generated_c_sha256_before_receipt'):
                reverted[name] = reverted[name].replace(self.expected[key].encode(), old[key].encode())
        self.assertEqual(reverted, prior)

        for name, data in prior.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        subprocess.run([sys.executable, '-I', '-B', str(self.root / million.BUILDER_PATH),
                        str(self.root / 'sharded/source'), str(self.root / study.LIBRARY)],
                       check=True, timeout=65, capture_output=True)
        program = """
import ctypes, errno, runpy, sys
from pathlib import Path
root = Path(sys.argv[1])
client = runpy.run_path(str(root / 'sharded/client.py'))
_, fast = client['_load_helpers'](root / 'bench')
assert (fast.MAX_PHASE_REQUESTS, fast.MAX_TOTAL_REQUESTS) == (4500000, 6300000)
run, _ = client['bind_engine'](root / 'sharded/libshard.so', fast)
fds = (ctypes.c_int * 8)()
row, stats = fast.Row(), fast.PhaseStats()
for count, want in [(4500000, 1), (6250000, -1)]:
    stats.start_ns = 7
    actual = run(fds, 64, 64, 1250000, 0, count, 4000000000, 1 << 62, 0, 8,
                 ctypes.byref(row), ctypes.byref(stats))
    assert actual == want
    assert stats.start_ns == (1 << 62 if want == 1 else 7)
    assert want == -1 or stats.system_errno == errno.EINVAL
"""
        subprocess.run([sys.executable, '-I', '-B', '-c', program, str(self.root)],
                       check=True, timeout=20)

    def test_stage_cold_and_repeat_bind_remote_probe_and_elf(self):
        study.campaign_inputs(self.root, self.files, initialize=True)
        stage, built = self.stage_fixture()
        actions, uploads = [], {}

        def get(host, command, **_):
            self.assertEqual(host, self.hosts['client'])
            code, action, prefix, boot, cutoff, manifest, expected, commands = command[command.index('-c') + 1:]
            compile(code, 'remote staging entry', 'exec')
            self.assertIn('admission = admission_probe(path, json.loads(commands), tmp)', code)
            self.assertIn('compiled sender changed during admission check', code)
            self.assertEqual((prefix, boot, int(cutoff)), (stage['prefix'], host['boot'], base.LAUNCH_AT))
            self.assertEqual(json.loads(expected), self.expected)
            self.assertEqual(json.loads(manifest), stage['recipe']['input_sha256'])
            self.assertEqual(json.loads(commands), million.probe_commands(self.hosts))
            actions.append(action)
            if action == 'prepare':
                uploads.clear()
                return ''
            self.assertEqual(uploads, json.loads(manifest))
            return json.dumps(built)

        def upload(host, source, target, sha):
            self.assertEqual(host, self.hosts['client'])
            self.assertEqual(base.sha(source), sha)
            uploads[target.removeprefix(stage['prefix'] + '/')] = sha

        remote = SimpleNamespace(get=get, upload=upload)
        with (patch.object(million.time, 'time', return_value=START),
              patch.object(study, 'preflight') as local_preflight,
              patch.object(study, 'live_helpers', return_value=(None, None, remote)),
              patch.object(study, 'idle'), patch.object(study, 'check_deployment')):
            for _ in range(2):
                self.assertEqual(million.stage(self.root, self.hosts, self.identity, self.vanilla,
                                               self.files, self.expected), stage)
        self.assertEqual(local_preflight.call_count, 2)
        self.assertEqual(actions, ['prepare', 'build', 'prepare', 'build'])
        self.assertEqual(study.load_stage(self.root, self.hosts['client'], self.files,
                                          self.expected, self.vanilla), stage)
        bad_stage, bad_build = self.stage_fixture(b'Mach-O or unbound ELF')
        with self.assertRaisesRegex(ValueError, 'archived Linux library'):
            million.parent.archive_staged_build(self.root, self.files, bad_stage, bad_build)

    def test_stage_and_live_budget_guard_before_host_actions(self):
        with (patch.object(million.time, 'time', return_value=million.FINISH_AT - 179),
              patch.object(study, 'preflight') as preflight, self.assertRaisesRegex(ValueError, 'stage')):
            million.stage(self.root, self.hosts, self.identity, self.vanilla, self.files, self.expected)
        preflight.assert_not_called()
        stage, _ = self.install_fixture()
        seconds = million.PHASE_SETUP_SECONDS + 3 * million.CASE_SECONDS
        with (patch.object(million.time, 'time', return_value=million.FINISH_AT - seconds),
              patch.object(study, 'live_helpers') as live, self.assertRaisesRegex(ValueError, 'controls')):
            million.acquire('controls', self.root, self.hosts, self.identity, stage)
        live.assert_not_called()

    def test_cold_replay_and_external_stage_hash_fail_closed(self):
        stage, observed = self.install_fixture()
        first = million.replay(self.root, self.files, self.expected)
        self.assertEqual(first, million.replay(self.root, self.files, self.expected))
        summary = base.load(first / 'summary.json')
        self.assertEqual(summary['status_counts'], {'unstarted': 9})
        self.assertEqual(summary['plan']['compiled_sender'], stage['library'])
        args = ['million64.py', 'replay', '--root', str(self.root), '--stage-sha256', observed]
        with patch.object(sys, 'argv', args), redirect_stdout(io.StringIO()) as output:
            million.main()
        self.assertEqual(output.getvalue().strip(), str(first))
        for name in ('staged-plan.json', 'remote-admission.json', 'generator/' + study.LIBRARY):
            path = self.root / name
            original = path.read_bytes()
            path.write_bytes(original + b'corruption')
            with patch.object(sys, 'argv', args), self.assertRaisesRegex(ValueError, 'pinned input differs'):
                million.main()
            path.write_bytes(original)

    def enable_small_rates(self):
        # Retain the real 2/5/4-second geometry, all workers, and raw validators.
        self.enterContext(patch.multiple(million, RATE=32, CONTROL_RATE=40))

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

    def capture_fixture(self, sequence, case, stage, *, adverse=False, start=None):
        start = START + 60 * sequence if start is None else start
        self.write(self.root / f'client-placement-{int(start - 2) * NS:019d}-{sequence:08x}.json',
                   dict(firmware=stage['firmware'], topology=stage['placement']))
        scheduler = (None if case.mode == 'linux' else
                     dict(pid=123, boot=self.hosts['server']['boot'], start_ticks=456))
        trial = million.trial_record(case, sequence, self.hosts, self.identity, stage, self.context,
                                    scheduler, f'{sequence:032x}', start, self.root)
        folder = self.root / case.ident
        cap = folder / ('capture-' + 'a' * 32)
        config = dict(host='10.10.1.1', port=case.port, size=64, rate=case.rate, active=64, registered=256,
                      warmup=trial['warmup'], count=trial['count'], shards=8, cpus=list(range(2, 10)),
                      drain_seconds=4, drain_ns=4 * NS, max_outstanding_bytes_per_connection=16 << 20,
                      bench_dir=stage['prefix'] + '/bench', library=stage['prefix'] + '/' + study.LIBRARY,
                      output=trial['remote']['client'] + '/raw')
        hashes = {key + '_sha256': stage[value] for key, value in (
            ('library', 'library'), ('producer', 'client.py'),
            ('fast_client', 'fast_client.py'), ('echo_client', 'echo_client.py'))}
        placements = [dict(cpu=k + 2, affinity=[k + 2]) for k in range(8)]
        meta = dict(generator='sharded-spin-poll', config=config, complete=True, control_complete=True,
                    errors=[], environment=dict(platform='linux', socketpair_fixture=False),
                    raw_rows=dict(clock='CLOCK_MONOTONIC'),
                    hashes={**hashes, 'library_build': self.expected}, phases=[],
                    workers=[dict(startup_placement=cpu) for cpu in placements])
        raw = cap / 'client/raw'
        raw.mkdir(parents=True)
        for name, epoch, count in [('warmup', NS, trial['warmup']), ('measure', 4 * NS, trial['count'])]:
            shards = []
            for k, cpu in enumerate(placements):
                offsets = [i * NS // case.rate for i in range(k, count, 8)]
                factor = 3 if name == 'measure' and adverse else 2
                data = b''.join(struct.pack('<QQQII', epoch + t, epoch + t, epoch + factor * t // 2 + 1, 64, 1)
                                for t in offsets)
                filename = f'{name}-shard-{k}.bin'
                (raw / filename).write_bytes(data)
                elapsed = factor * offsets[-1] // 2 + 1
                shards.append(dict(file=filename, shard_id=k, sha256=study.digest(data), result=0,
                                   malformed_ok_rows=0, placement_before=cpu, placement_after=cpu,
                                   native_entry_ns=epoch - NS // 20, native_return_ns=epoch + elapsed + 1,
                                   engine_stats=dict(start_ns=epoch, elapsed_ns=elapsed,
                                                     high_water=1, error_status=0)))
            meta['phases'].append(dict(name=name, epoch_ns=epoch, count=count, shards=shards,
                                       deadline_ns=epoch + (count - 1) * NS // case.rate + 4 * NS,
                                       all_workers_done_ns=max(s['native_return_ns'] for s in shards) + 1))
        self.write(raw / 'metadata.json', meta)
        if case.mode == 'linux':
            workers = []
            for k in range(64):
                warm = (trial['warmup'] + 63 - k) // 64
                measure = (trial['count'] + 63 - k) // 64
                workers.append(dict(connection=k, warmup_frames=warm, measured_frames=measure,
                                    expected_bytes=(warm + measure) * 64, echoed_bytes=(warm + measure) * 64,
                                    error=None, exit_code=0, assigned_cpu=2 + k % 8, actual_affinity=[2 + k % 8]))
            peer_config = dict(bind='10.10.1.1', port=case.port, listening_port=case.port, registered=256,
                               active=64, size=64, warmup=trial['warmup'], count=trial['count'],
                               worker_cpus=list(range(2, 10)), require_peer_eof=True)
            self.write(cap / 'server/peer/summary.json', dict(complete=True, errors=[], client_eof_verified=True,
                                                               config=peer_config, workers=workers))
        else:
            server = cap / 'server/server'
            self.write(server / 'host.json', dict(complete=True, errors=[], runtime_cpu_ns=1, iokernel_cpu_ns=2))
            report = dict(mode=case.mode, warmup_completed=trial['warmup'], measured_completed=trial['count'],
                          errors=0, cpu_start_ns=0, cpu_end_ns=1)
            (server / 'server.log').write_text(
                f'directpath enabled\nselected queue steering mode\n0000:41:00.0\nLISTENING {case.port}\n'
                + json.dumps(report, separators=(',', ':')) + '\n')
        self.write(folder / 'client-stage.json', stage)
        self.write(folder / 'intent.json', trial)
        for after in (False, True):
            name = 'after' if after else 'before'
            probes = {}
            for role, h in self.hosts.items():
                has_addr = role == 'client' or scheduler is None
                probe = dict(time=start + (30 if after else -1), counters={'rx_errors': 0},
                             boot=h['boot'], timer=f'ActiveState=active\nSubState=waiting\nTriggers={base.TIMER}.service',
                             guard='/run/junction-dec02-extra-329924/host-lifecycle.py clean '
                                   f'/run/junction-dec02-extra-329924/placement.json {role} Restart=on-failure',
                             cgroup_v2=True, busy=[], bdf=h['bdf'], mac=h['data_mac'],
                             speed=25000, mtu=1500, carrier='1',
                             addresses=[[h['ipv4'], 24]] if has_addr else [],
                             route=[dict(dev=h['logical_interface'], prefsrc=h['ipv4'])] if has_addr else [])
                if role == 'server' and scheduler:
                    argv = base.expected_scheduler(h)
                    probe.update(config=base.CONFIG, scheduler=dict(
                        pid=scheduler['pid'], start_ticks=str(scheduler['start_ticks']), argv=argv, exe=argv[0]))
                probes[role] = probe
            self.write(folder / f'{name}.json', probes)
            self.write(folder / f'ports-{name}.json', {role: self.port_fixture(role, after) for role in base.ROLES})
        self.seal_fixture(folder, cap, trial)
        return folder, cap, trial

    def seal_fixture(self, folder, cap, trial):
        mirrors, seals = {}, {}
        for role in base.ROLES:
            host = self.hosts[role]
            server = role == 'server'
            self.write(folder / (role + '-exit.json'), 0)
            (cap / role / '.sealed').touch()
            self.write(cap / role / '.launch.json', dict(
                boot=host['boot'], time=trial['started'] + (1 if server else 2),
                cgroup='0::/system.slice/' + trial['unit'], files=trial['deployment_sha256'][role],
                monotonic_ns=104 * NS if server else NS // 2))
            seals[role] = dict(unit_empty=True, exists=True, boot=host['boot'], unit=trial['unit'],
                               monotonic_ns=113 * NS if server else 13 * NS)
            archive = cap / (role + '.tar.gz')
            with tarfile.open(archive, 'w:gz') as packed:
                packed.add(cap / role, arcname='.')
            mirrors[role] = base.sha(archive)
            self.write(cap / (role + '-remote-sha256.json'), self.auditors['inventory'](archive))
        self.write(folder / 'server-seal.json', seals['server'])
        self.write(folder / 'closed.json', dict(capture=cap.name, mirrors=mirrors, sealed=seals,
                                                finished=trial['started'] + 40))
        self.write(cap / 'trial.json', {**trial, 'client_exit': 0, 'server_exit': 0, 'mirrors': mirrors})

    def controls_fixture(self, stage):
        cases = million.cases_for('controls')
        return [self.capture_fixture(seq, case, stage) for seq, case in cases]

    def run_with_live_mocks(self, stage, *, now=START + 225):
        # No live subprocess. This executes the actual phase gate and loop,
        # replacing only physical actions and the capture writer.
        configs = SimpleNamespace(phase=Mock(return_value=nullcontext()))
        stack = SimpleNamespace(period=Mock(return_value=nullcontext()), transition=Mock())
        real_load = base.load

        def load(path):
            return dict(pid=123) if path.name == 'current-scheduler.json' else real_load(path)

        def workload_gate(case, folder, trial):
            self.assertEqual(trial['continuation_gate_sha256'], base.sha(self.root / million.GATE))
            self.assertLessEqual(base.load(self.root / million.GATE)['verified_at'], trial['started'])

        with (patch.object(million.time, 'time', return_value=now),
              patch.object(study, 'live_helpers', return_value=(configs, stack, None)) as live,
              patch.object(study, 'check_deployment', return_value=self.context),
              patch.object(study, 'idle'), patch.object(base, 'probe', return_value={}),
              patch.object(base, 'check_probe'), patch.object(study.refined, 'collect_ports', return_value={}),
              patch.object(base, 'load', side_effect=load),
              patch.object(base, 'run_workload', side_effect=workload_gate) as workload,
              patch.object(study, 'close_trial') as close, redirect_stdout(io.StringIO())):
            million.acquire('continuation', self.root, self.hosts, self.identity, stage)
        return live, configs, stack, workload, close

    def test_hot_gate_requires_three_actual_controls_and_runs_in_fixed_order(self):
        self.enable_small_rates()
        stage, _ = self.install_fixture()
        controls = self.controls_fixture(stage)
        path = controls[1][1] / 'client/raw/measure-shard-0.bin'
        original = path.read_bytes()
        path.write_bytes(b'bad raw')
        with (patch.object(study, 'live_helpers') as live,
              self.assertRaisesRegex(ValueError, 'three fresh raw-verified Linux controls')):
            million.acquire('continuation', self.root, self.hosts, self.identity, stage)
        live.assert_not_called()
        self.assertFalse((self.root / million.GATE).exists())
        path.write_bytes(original)
        live, configs, stack, workload, close = self.run_with_live_mocks(stage)
        configs.phase.assert_called_once_with('fast10')
        stack.period.assert_called_once_with('junction')
        stack.transition.assert_called_once_with('linux')
        self.assertEqual([c.args[0] for c in workload.call_args_list], list(million.schedule())[3:])
        self.assertEqual(close.call_count, 6)
        self.assertEqual(live.call_count, 1)

    def test_control_seals_must_follow_launch_and_client_execution(self):
        self.enable_small_rates()
        stage, _ = self.install_fixture()
        (folder, cap, trial), *_ = self.controls_fixture(stage)
        closed_path = folder / 'closed.json'
        metadata = cap / 'client/raw/metadata.json'
        control_cases = million.cases_for('controls')
        failures = {
            'server_before_launch': 'server: seal did not follow launch',
            'client_before_warmup': 'client warmup: phase execution',
            'client_before_native_return': 'invalid native execution window',
            'wrong_clock': 'client phase clock does not match',
        }
        for failure, expected_error in failures.items():
            with self.subTest(failure=failure):
                original_meta = base.load(metadata)
                meta = base.load(metadata)
                measure = meta['phases'][1]
                if failure == 'client_before_native_return':
                    # The rows, C engine and aggregate timestamp all fit.
                    # A worker's observed return still contradicts the seal.
                    measure['shards'][0]['native_return_ns'] = 13 * NS + 1
                elif failure == 'wrong_clock':
                    meta['raw_rows']['clock'] = 'CLOCK_REALTIME'
                self.write(metadata, meta)
                self.seal_fixture(folder, cap, trial)
                closed = base.load(closed_path)
                if failure == 'server_before_launch':
                    closed['sealed']['server']['monotonic_ns'] = 104 * NS - 1
                elif failure == 'client_before_warmup':
                    closed['sealed']['client']['monotonic_ns'] = NS // 2 + 1
                self.write(closed_path, closed)

                rows = million.rows_for(self.root, control_cases, self.hosts, self.identity, stage)
                self.assertEqual([row['status'] for row in rows],
                                 ['chronology_failed', 'sustained', 'sustained'])
                self.assertEqual(rows[0]['observed_status'], 'sustained')
                self.assertIn(expected_error, rows[0]['chronology_error']['message'])
                with (patch.object(study, 'live_helpers') as live,
                      patch.object(base, 'run_workload') as workload,
                      self.assertRaisesRegex(ValueError, 'three fresh raw-verified Linux controls')):
                    million.acquire('continuation', self.root, self.hosts, self.identity, stage)
                live.assert_not_called()
                workload.assert_not_called()
                self.assertFalse((self.root / million.GATE).exists())
                self.write(metadata, original_meta)
                self.seal_fixture(folder, cap, trial)

    def test_hot_replay_per_arm_and_prospective_chronology(self):
        self.enable_small_rates()
        stage, _ = self.install_fixture()
        controls = self.controls_fixture(stage)
        with patch.object(million.time, 'time', return_value=START + 225):
            rows = million.rows_for(self.root, million.cases_for('controls'), self.hosts, self.identity, stage)
            gate = dict(million.control_inputs(self.root, rows), verified_at=START + 225)
        self.write(self.root / million.GATE, gate)
        for sequence, case in million.cases_for('continuation'):
            self.capture_fixture(sequence, case, stage, adverse=case.mode == 'native')

        output = million.replay(self.root, self.files, self.expected)
        self.assertEqual(million.replay(self.root, self.files, self.expected), output)
        report = base.load(output / 'summary.json')
        self.assertEqual(report['status_counts'], {'measured_adverse': 3, 'sustained': 6})
        self.assertEqual(report['arms']['direct']['lower'], 32)
        self.assertIsNone(report['arms']['direct']['adverse_high'])
        self.assertIsNone(report['arms']['native']['lower'])
        self.assertEqual(report['arms']['native']['adverse_high'], 32)
        self.assertIsNone(report['arms']['native']['strict_bracket'])
        self.assertEqual(report['arms']['direct']['complete'], 3)

        # A loss increment invalidates the independently closed control and
        # prevents every Junction finding from surviving a later raw replay.
        port_path = controls[2][0] / 'ports-after.json'
        counters = base.load(port_path)
        counters['server']['ethtool']['rx_crc_errors_phy'] = 1
        self.write(port_path, counters)
        report = base.load(million.replay(self.root, self.files, self.expected) / 'summary.json')
        self.assertEqual(report['status_counts'],
                         {'continuation_gate_failed': 6, 'network_evidence': 1, 'sustained': 2})
        self.assertIsNone(report['arms']['direct']['lower'])
        self.assertIsNone(report['arms']['native']['adverse_high'])

    def test_fabricated_high_water_and_out_of_order_controls_fail_gate(self):
        self.enable_small_rates()
        stage, _ = self.install_fixture()
        controls = self.controls_fixture(stage)
        folder, cap, trial = controls[0]
        metadata = cap / 'client/raw/metadata.json'
        meta = base.load(metadata)
        meta['phases'][1]['shards'][0]['engine_stats']['high_water'] = 0
        self.write(metadata, meta)
        self.seal_fixture(folder, cap, trial)
        rows = million.rows_for(self.root, million.cases_for('controls'), self.hosts, self.identity, stage)
        self.assertEqual(rows[0]['status'], 'evidence_failed')
        self.assertIn('ring depth', rows[0]['evidence_error']['message'])
        first_closed = folder / 'closed.json'
        change = base.load(first_closed)
        change['finished'] = START + 130
        self.write(first_closed, change)
        rows = million.rows_for(self.root, million.cases_for('controls'), self.hosts, self.identity, stage)
        self.assertEqual(rows[1]['status'], 'chronology_failed')
        with self.assertRaisesRegex(ValueError, 'three fresh raw-verified'):
            million.control_inputs(self.root, rows)


if __name__ == '__main__':
    unittest.main(verbosity=2)

"""Small archived-campaign fixtures for the offline 4 KiB reducer."""
import csv
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tarfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import port_counters
import refined_analysis as analysis

base = analysis.base
refined = analysis.refined
NS = analysis.NS
# This mini grid still schedules more than 256 arrivals on each connection.
RATES = (8320, 8480, 8640, 8800, 8960)


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) + '\n')


def placement(hosts, trial, at):
    reports = {}
    for role, host in hosts.items():
        timer = f'ActiveState=active\nSubState=waiting\nTriggers={base.TIMER}.service'
        guard = ('/run/junction-dec02-extra-329924/host-lifecycle.py clean '
                 f'/run/junction-dec02-extra-329924/placement.json {role}\nRestart=on-failure')
        addr = role == 'client' or trial['mode'] == 'linux'
        route = [{'dev': host['logical_interface'], 'prefsrc': host['ipv4']}] if addr else []
        scheduler = trial['scheduler'] if role == 'server' else None
        process = None
        if scheduler:
            argv = base.expected_scheduler(host)
            process = dict(pid=scheduler['pid'], exe=argv[0], argv=argv,
                           start_ticks=str(scheduler['start_ticks']))
        reports[role] = dict(boot=host['boot'], time=at, timer=timer, guard=guard, cgroup_v2=True,
                             busy=[], bdf=host['bdf'], mac=host['data_mac'], speed=25000, mtu=1500,
                             carrier='1', addresses=[[host['ipv4'], 24]] if addr else [],
                             route=route, scheduler=process, config=base.CONFIG,
                             counters={'rx_bytes': 1000, 'rx_errors': 0})
    return reports


def port_snapshot(host, at, after, missing_packet=False):
    pin = port_counters._pin(host)
    identity = dict(**pin, speed_mbps=25000, ifindex=2, carrier_changes=1,
                    device_path='/sys/devices/pci0000:40/0000:41:00.0', device_link='../..')
    deltas = dict(rx_bytes_phy=8_000_000_000, tx_bytes_phy=9_000_000_000,
                  rx_packets_phy=8_000_000, tx_packets_phy=9_000_000)
    ethtool = {name: 100 + (deltas.get(name, 0) if after else 0)
               for name in port_counters._ETHTOOL_COUNTERS}
    if missing_packet:
        ethtool['tx_packets_phy'] = None
    return dict(identity=identity, commands=port_counters._commands(pin['interface']),
                start_ns=at, end_ns=at + NS, ethtool=ethtool, netdev={})


def phase_metadata(name, start_id, count, epoch, rate):
    active = epoch is not None
    last = epoch + (count - 1) * NS // rate if active else None
    deadline = last + analysis.DRAIN_NS if active else None
    phase = dict(name=name, first_global_id=start_id, count=count, epoch_ns=epoch,
                 last_intended_ns=last, deadline_ns=deadline,
                 grid_end_exclusive_ns=epoch + count * NS // rate if active else None,
                 all_workers_done_ns=epoch + (count // rate) * NS + NS // 2 if active else None,
                 shards=[])
    for k, cpu in enumerate(analysis.CPUS):
        pin = dict(cpu=cpu, affinity=[cpu]) if active else None
        end = phase['all_workers_done_ns'] - NS // 10 if active else None
        stats = dict(start_ns=epoch if active else 0, elapsed_ns=end - epoch if active else 0,
                     thread_cpu_ns=0, high_water=1 if active else 0, error_connection=-1,
                     error_status=0, system_errno=0)
        phase['shards'].append(dict(
            file=f'{name}-shard-{k}.bin', row_count=count // 8, bytes=count // 8 * analysis.RAW_ROW.size,
            shard_id=k, first_phase_index=k, phase_index_stride=8, result=0 if active else None,
            error=None, placement_before=pin, placement_after=pin, engine_stats=stats,
            native_entry_ns=epoch - NS // 10 if active else None, native_return_ns=end,
            global_error_connection=None, status_counts={'ok' if active else 'unscheduled': count // 8},
            malformed_ok_rows=0,
        ))
    return phase


def record_overflow(raw, meta, rate, fake):
    warm, measure = meta['phases']
    epoch = warm['epoch_ns']
    for shard, unstarted in zip(warm['shards'], measure['shards'], strict=True):
        k = shard['shard_id']
        data = bytearray()
        accepted = rejected = 0
        for i in range(shard['row_count']):
            release = epoch + (k + 8 * i) * NS // rate
            if i % 8 == 0 and i >= 8 * 256:
                data.extend(analysis.RAW_ROW.pack(release, 0, 0, 0, 2))
                rejected += 1
            else:
                complete = warm['all_workers_done_ns'] - NS // 5 if i % 8 == 0 else release + 10
                data.extend(analysis.RAW_ROW.pack(release, release, complete, 4096, 1))
                accepted += 1
        shard.update(result=1, global_error_connection=k,
                     status_counts=dict(ok=accepted, overload=rejected))
        shard['engine_stats'].update(error_status=2, error_connection=0, high_water=256)
        if fake and k == 0:
            # Consistent hashes and plausible text with no matching numeric engine status.
            shard['engine_stats']['error_status'] = 7
        for piece, content in ((shard, data), (unstarted, bytes(unstarted['bytes']))):
            (raw / piece['file']).write_bytes(content)
            piece['sha256'] = hashlib.sha256(content).hexdigest()
        meta['errors'].append(f'warmup shard {k}: overload, connection {k}, errno 0')


def client_artifacts(copy, trial, stage, outcome, tick):
    raw = copy / 'client/raw'
    raw.mkdir(parents=True)
    failure = outcome in ('failed', 'ring', 'fake_ring')
    argv = trial['client_argv']
    config = dict(host='10.10.1.1', port=trial['port'], size=4096, registered=256, active=64,
                  rate=trial['rate'], warmup=trial['warmup'], count=trial['count'], cpus=analysis.CPUS,
                  shards=8, drain_seconds=4, drain_ns=4 * NS,
                  max_outstanding_bytes_per_connection=1 << 20, max_send_attempts_per_request=4352)
    for key in ('library', 'output', 'bench_dir'):
        config[key] = argv[argv.index('--' + key.replace('_', '-')) + 1]
    meta = dict(
        schema_version=1, generator='sharded-spin-poll', config=config, complete=not failure,
        control_complete=not failure, errors=[],
        environment=dict(platform='linux', socketpair_fixture=False),
        hashes={**{k: stage[v] for k, v in analysis.GENERATOR_HASHES.items()},
                'library_build': dict(abi=1, engine='spin-poll', platform='linux',
                                      **{k: stage[k] for k in analysis.BUILD_SOURCES})},
        raw_rows=dict(format='<QQQII', row_bytes=32, fields=analysis.ROW_FIELDS,
                      status_codes=analysis.STATUSES, clock='CLOCK_MONOTONIC',
                      phase_index='first_phase_index + phase_index_stride * local_row_index',
                      global_id='first_global_id + phase_index', connection='phase_index % active',
                      intended_ns='epoch_ns + floor(phase_index * 1000000000 / rate)'),
        workers=[dict(shard_id=k, connection_indices=list(range(k, 64, 8)), requested_cpu=cpu,
                      native_thread_id=100 + k, startup_error=None,
                      startup_placement=dict(cpu=cpu, affinity=[cpu]))
                 for k, cpu in enumerate(analysis.CPUS)],
        phases=[phase_metadata('warmup', 0, trial['warmup'], tick + 2 * NS, trial['rate']),
                phase_metadata('measure', trial['warmup'], trial['count'],
                               None if failure else tick + 5 * NS, trial['rate'])],
    )
    if outcome in ('ring', 'fake_ring'):
        record_overflow(raw, meta, trial['rate'], outcome == 'fake_ring')
    if not failure:
        for phase in meta['phases']:
            epoch = phase['epoch_ns']
            for shard in phase['shards']:
                data = analysis.RAW_ROW.pack(epoch, epoch, epoch, trial['size'], 1) * shard['row_count']
                (raw / shard['file']).write_bytes(data)
                shard['sha256'] = hashlib.sha256(data).hexdigest()
    save(raw / 'metadata.json', meta)
    save(raw / 'fixture-outcome.json', outcome)
    return meta


def server_artifacts(copy, trial, meta, outcome, tick):
    if trial['mode'] == 'linux':
        save(copy / 'server/peer/summary.json',
             dict(wall_clock='monotonic_ns', config={'timeout': 30},
                  workers=[dict(wall_start_ns=tick + 2 * NS, wall_end_ns=tick + 11 * NS)]))
        return
    failed = outcome in ('ring', 'fake_ring')
    argv = trial['server_argv']
    lines = [f"LISTENING {trial['port']}"]
    if not failed:
        lines.extend(('MEASURE_START', 'MEASURE_END'))
    marks = [dict(line=line, pipe_read_before_ns=tick + (i + 3) * NS,
                  pipe_read_after_ns=tick + (i + 3) * NS + 1) for i, line in enumerate(lines)]
    report = dict(command=argv[argv.index('--') + 1:], network_pid=trial['scheduler']['pid'],
                  network_exe=argv[argv.index('--network-exe') + 1], timeout_seconds=52,
                  log_complete=True, complete=not failed, returncode=int(failed), markers=marks,
                  errors=['missing protocol markers: MEASURE_START, MEASURE_END',
                          'runtime exited with return code 1'] if failed else [])
    save(copy / 'server/server/host.json', report)
    if failed:
        nic = trial['scheduler']['argv']
        bdf = nic[nic.index('nicpci') + 1]
        lines[:0] = ['cfg: storage disabled, directpath enabled, transparent hugepages disabled',
                     'directpath: using pci address from iokernel: ' + bdf,
                     'directpath_init: selected queue steering mode']
        warm = sum(s['status_counts']['ok'] for s in meta['phases'][0]['shards'])
        lines.extend(('connection 255 ended before the request target: EOF (0 bytes of a partial frame)',
                      f"run failed after {warm}/{trial['warmup']} warm-up and 0/{trial['count']} measured echoes",
                      '[  4.231987] CPU 04| <5> proc: pid 1 exiting with code 1'))
    (copy / 'server/server/server.log').write_text('\n'.join(lines) + '\n')


def replay_fixture(copy):
    """Stand in only for the NumPy complete-trace reduction. Custody replay is real."""
    outcome = base.load(copy / 'client/raw/fixture-outcome.json')
    if outcome in ('failed', 'ring', 'fake_ring'):
        return dict(valid=False, complete=False)
    adverse = outcome in ('adverse', 'late')
    return dict(valid=True, complete=True, timely=outcome != 'late', within_rate=not adverse,
                sustainable=not adverse, adverse=adverse, interior_shortfall_streak=2 if adverse else 0,
                p99_us=25, release_p99_us=24)


def trial_artifacts(root, case, seq, hosts, stage, started, outcome, missing_packet):
    token = f'{seq:032x}'
    tick = seq * 100 * NS
    folder = root / case.ident
    copy = folder / ('capture-' + token)
    copy.mkdir(parents=True)
    shutil.copyfile(root / 'client-stage.json', folder / 'client-stage.json')
    remote = {role: base.remote_path(host, case.ident, token) for role, host in hosts.items()}
    scheduler = None if case.mode == 'linux' else dict(pid=160, boot=base.BOOTS['server'], start_ticks=80, argv=base.expected_scheduler(hosts['server']))
    argv = base.commands(case, hosts, remote, scheduler['pid'] if scheduler else None, 20013)
    trial = dict(ident=case.ident, mode=case.mode, size=case.size, rate=case.rate, rep=case.rep,
                 sequence=seq, token=token, unit='junction-echo-max-' + token + '.service',
                 started=started, port=case.port, warmup=2 * case.rate, count=5 * case.rate,
                 warm_seconds=2, measure_seconds=5, remote=remote, scheduler=scheduler,
                 user_context={role: dict(uid=20013, cwd='/users/jahnke') for role in base.ROLES},
                 server_argv=argv['server'], client_argv=argv['client'], source_sha256=base.source_hashes())
    trial['launch_argv'] = {role: base.wrapped(case, role, trial) for role in base.ROLES}
    trial['ssh_argv'] = {role: base.run_case.ssh(role, trial['launch_argv'][role]) for role in base.ROLES}
    save(folder / 'intent.json', trial)
    save(folder / 'before.json', placement(hosts, trial, started - 1))
    save(folder / 'after.json', placement(hosts, trial, started + 19))
    for after, phase in ((False, 'before'), (True, 'after')):
        save(folder / f'ports-{phase}.json', {
            role: port_snapshot(host, tick + (12 * NS if after else 0), after,
                                missing_packet and role == 'client')
            for role, host in hosts.items()
        })
    meta = client_artifacts(copy, trial, stage, outcome, tick)
    server_artifacts(copy, trial, meta, outcome, tick)
    mirrors = {}
    code = int(outcome in ('failed', 'ring', 'fake_ring'))
    for off, role in enumerate(base.ROLES):
        role_dir = copy / role
        save(role_dir / '.launch.json', dict(time=started + 1 + off, boot=base.BOOTS[role],
                                             cgroup='0::/system.slice/' + trial['unit']))
        (role_dir / '.sealed').touch()
        save(folder / (role + '-exit.json'), code)
        save(copy / (role + '-remote-sha256.json'),
             {str(f.relative_to(role_dir)): base.sha(f) for f in sorted(role_dir.rglob('*')) if f.is_file()})
        archive = copy / (role + '.tar.gz')
        with tarfile.open(archive, 'w:gz') as packed:
            packed.add(role_dir, arcname='.')
        mirrors[role] = base.sha(archive)
    save(copy / 'trial.json', dict(**trial, client_exit=code, server_exit=code, mirrors=mirrors))
    save(folder / 'closed.json', dict(capture=copy.name, finished=started + 25, mirrors=mirrors,
                                      sealed={r: dict(exists=True, unit_empty=True) for r in base.ROLES}))


def fixture(root):
    sealed = base.LAUNCH_AT - 8000
    for name, source in base.FROZEN.items():
        shutil.copyfile(source, root / name)
    save(root / 'inputs.json', dict(sha256={n: base.sha(root / n) for n in base.FROZEN},
                                    sources=base.source_hashes(), launch_at=base.LAUNCH_AT,
                                    stop_at=base.STOP_AT, cpus=base.CPUS, registered=256, active=64,
                                    warm=2, measure=5))
    save(root / 'fixed-plan.json', dict(sealed_ns=sealed * NS, contract=refined.contract()))
    hosts, identity, stage = base.campaign_inputs(root)
    for seq, (role, hashes) in enumerate(base.hashes_by_role(hosts, identity, stage).items(), 1):
        save(root / f'deployment-{(sealed + seq) * NS}-12345678.json',
             dict(role=role, actual=hashes, expected=hashes))
    save(root / f'client-placement-{(sealed + 3) * NS}-12345678.json',
         dict(firmware=stage['firmware'], topology=stage['placement']))
    for seq, case in enumerate(refined.schedule(), 1):
        rate = case.rate * 4 // 5 if case.mode == 'linux' else case.rate
        idx = RATES.index(rate)
        if case.mode == 'linux':
            outcome = 'failed' if idx == 4 and case.rep == 3 else 'sustained'
        elif case.mode == 'direct':
            outcome = ('sustained', 'sustained', 'late' if case.rep == 2 else 'adverse',
                       'adverse', 'adverse')[idx]
        else:
            outcome = ('sustained', 'fake_ring' if case.rep == 1 else 'late', 'ring',
                       'adverse' if case.rep != 1 else 'late', 'adverse')[idx]
        missing = case.mode == 'linux' and idx == 1 and case.rep == 2
        trial_artifacts(root, case, seq, hosts, stage, sealed + seq * 100, outcome, missing)


class RefinedAnalysisTests(unittest.TestCase):
    def test_frozen_grid(self):
        cases = list(refined.schedule())
        self.assertEqual(len(cases), 45)
        self.assertEqual((cases[0].mode, cases[0].rate), ('linux', 500000))
        self.assertEqual((cases[15].mode, cases[15].rate), ('direct', 368000))
        self.assertEqual((cases[25].mode, cases[25].rate), ('native', 400000))
        self.assertEqual(len({case.port for case in cases}), 45)

    def test_archived_reduction(self):
        with TemporaryDirectory() as scratch, patch.object(refined, 'RATES', RATES), \
                patch.dict(sys.modules, {'read_case': SimpleNamespace(read=replay_fixture)}):
            scratch = Path(scratch)
            root = scratch / 'archive'
            root.mkdir()
            fixture(root)
            cells, summary = analysis.reduce_campaign(root)
            by_id = {c['id']: c for c in cells}
            self.assertTrue(summary['campaign_verified'], summary['order_errors'])
            self.assertTrue(summary['complete_schedule'])
            direct, native = (summary['modes'][mode] for mode in ('direct', 'native'))
            self.assertEqual((direct['lower'], direct['reference_clean_lower']), RATES[1::-1])
            self.assertEqual(direct['strict_interval']['upper'], RATES[3])
            self.assertEqual(direct['operational_interval']['upper'], RATES[3])
            self.assertEqual(direct['strict_interval']['intermediate_rates'], [RATES[2]])
            self.assertEqual(direct['grid'][2]['adverse_repeats'], 2)
            self.assertEqual(native['lower'], RATES[0])
            self.assertIsNone(native['strict_interval']['upper'])
            self.assertEqual(native['operational_interval']['upper'], RATES[2])
            self.assertEqual(native['grid'][2]['warm_overflow_repeats'], 3)
            self.assertEqual(native['grid'][4]['clean_reference_repeats'], 2)
            ring = by_id[f'native-s4096-r{RATES[2]}-b2']
            self.assertIsNone(ring['client_phase_clocks']['measure']['epoch_ns'])
            self.assertEqual(ring['ring_evidence'][0]['first_overload']['phase_index'], 8 * 8 * 256)
            fake = by_id[f'native-s4096-r{RATES[1]}-b1']
            self.assertEqual(fake['status'], 'failed')
            self.assertFalse(fake['warm_ring_overflow'])
            self.assertTrue(any('engine did not report' in s for s in fake['issues']))
            control = by_id[f'linux-s4096-r{5 * RATES[1] // 4}-b2']
            self.assertEqual(control['status'], 'nonqualifying')
            self.assertTrue(control['ports']['client']['clean'])
            self.assertIsNone(control['ports']['client']['ethtool_deltas']['tx_packets_phy'])
            self.assertFalse(control['reserve'])
            port = control['ports']['server']
            self.assertEqual(port['interval'], dict(min_ns=11 * NS, max_ns=13 * NS, midpoint_ns=12 * NS))
            self.assertEqual(port['brackets']['before'], dict(start_ns=control['sequence'] * 100 * NS,
                                                             end_ns=(control['sequence'] * 100 + 1) * NS))
            self.assertAlmostEqual(port['utilization']['rx']['link_fraction_midpoint'], 64 / (25 * 12))
            self.assertIsNone(port['netdev_deltas']['rx_errors'])
            self.assertEqual(summary['observations']['physical']['server']['monotonic_min_ns'], 100 * NS)

            outputs = ('cells.csv', 'decision.json')
            analysis.write_reports(cells, summary, scratch / 'one')
            analysis.write_reports(*analysis.reduce_campaign(root), scratch / 'two')
            for name in outputs:
                report = (scratch / 'one' / name).read_bytes()
                self.assertEqual(report, (scratch / 'two' / name).read_bytes())
                self.assertNotIn(str(scratch).encode(), report)
            with (scratch / 'one/cells.csv').open(newline='') as stream:
                self.assertEqual(len(list(csv.DictReader(stream))), 45)

            # Damage one real role archive and one invalid trial's launch.
            corrupt_id = f'direct-s4096-r{RATES[3]}-b2'
            archive = root / by_id[corrupt_id]['capture'] / 'client.tar.gz'
            with archive.open('ab') as stream:
                stream.write(b'corruption')
            drift_id = f'native-s4096-r{RATES[2]}-b1'
            intent = root / drift_id / 'intent.json'
            record = base.load(intent)
            record['launch_argv']['client'][-1] = 'wrong bench directory'
            save(intent, record)
            last = root / list(refined.schedule())[-1].ident
            shutil.rmtree(last)
            cells, summary = analysis.reduce_campaign(root)
            by_id = {c['id']: c for c in cells}
            self.assertTrue(summary['campaign_verified'])
            self.assertFalse(summary['complete_schedule'])
            self.assertEqual(by_id[last.name]['status'], 'missing')
            self.assertFalse(by_id[corrupt_id]['d24_adverse'])
            self.assertTrue(any('archive digest mismatch' in s for s in by_id[corrupt_id]['issues']))
            self.assertFalse(by_id[drift_id]['warm_ring_overflow'])
            self.assertTrue(any('launch argv differs' in s for s in by_id[drift_id]['issues']))
            self.assertIsNone(summary['modes']['direct']['strict_interval']['upper'])
            self.assertIsNone(summary['modes']['native']['operational_interval']['upper'])

            case = next(c for c in refined.schedule() if c.ident == ring['id'])
            folder = root / case.ident
            copy = folder / base.load(folder / 'closed.json')['capture']
            log = copy / 'server/server/server.log'
            original = log.read_text()
            log.write_text(original.replace('queue steering mode', 'other mode'))
            with self.assertRaisesRegex(ValueError, 'directpath startup'):
                analysis.junction_server(copy, base.load(folder/'intent.json'), None, ring['ring_evidence'])
            log.write_text(original)
            wrong_nic = base.load(folder/'intent.json')
            idx = wrong_nic['scheduler']['argv'].index('nicpci') + 1
            correct_bdf = wrong_nic['scheduler']['argv'][idx]
            wrong_nic['scheduler']['argv'][idx] = '0000:99:00.0'
            log.write_text(original.replace(correct_bdf, '0000:99:00.0'))
            with self.assertRaisesRegex(ValueError, 'directpath startup'):
                analysis.junction_server(copy, wrong_nic, None, ring['ring_evidence'], server_bdf=correct_bdf)
            log.write_text(original)

            # An overlapping intent invalidates campaign-level attribution.
            first, second = [root / c.ident for c in list(refined.schedule())[:2]]
            intent = base.load(second / 'intent.json')
            intent['started'] = base.load(first / 'closed.json')['finished'] - 1
            save(second / 'intent.json', intent)
            self.assertTrue(analysis.reduce_campaign(root)[1]['order_errors'])
            plan = base.load(root / 'fixed-plan.json')
            plan['contract']['order'][0][1] += 1
            save(root / 'fixed-plan.json', plan)
            rejected = analysis.reduce_campaign(root)[1]
            self.assertFalse(rejected['campaign_verified'])
            self.assertIn('sealed refinement contract mismatch', rejected['campaign_error'])
            identity = root / 'identity-final.json'
            save(identity, dict(base.load(identity), unrelated_receipt=123))
            inputs = base.load(root / 'inputs.json')
            inputs['sha256'][identity.name] = base.sha(identity)
            save(root / 'inputs.json', inputs)
            with self.assertRaisesRegex(ValueError, 'original staged artifacts'):
                analysis.campaign(root)

    def test_binary_overload_must_prove_full_connection(self):
        with TemporaryDirectory() as scratch:
            raw = Path(scratch)
            rate = RATES[0]
            trial = dict(rate=rate, size=4096)
            warm = phase_metadata('warmup', 0, 2 * rate, 100 * NS, rate)
            measure = phase_metadata('measure', 2 * rate, 5 * rate, None, rate)
            meta = dict(phases=[warm, measure], errors=[])
            record_overflow(raw, meta, rate, False)
            shard = warm['shards'][0]
            row_path = raw / shard['file']
            data = bytearray(row_path.read_bytes())
            self.assertEqual(analysis.warm_overflow_rows(data, warm, shard, trial)['high_water_frames'], 256)
            late_entry = dict(shard, native_entry_ns=warm['epoch_ns'] + shard['engine_stats']['elapsed_ns'])
            with self.assertRaisesRegex(ValueError, 'invalid release'):
                analysis.warm_overflow_rows(data, warm, late_entry, trial)
            release, sent, _, octets, status = analysis.RAW_ROW.unpack_from(data)
            analysis.RAW_ROW.pack_into(data, 0, release, sent, sent, octets, status)
            row_path.write_bytes(data)
            shard['sha256'] = hashlib.sha256(data).hexdigest()
            with self.assertRaisesRegex(ValueError, 'unexpected status, timing or occupancy'):
                analysis.warm_overflow_rows(analysis.raw_bytes(raw, shard), warm, shard, trial)

    def test_completed_row_engine_interval(self):
        with TemporaryDirectory() as name:
            raw = Path(name)
            data = analysis.RAW_ROW.pack(101, 102, 104, 64, 1)
            (raw/'rows.bin').write_bytes(data)
            shard = dict(row_count=1, file='rows.bin', bytes=len(data), sha256=hashlib.sha256(data).hexdigest(),
                         native_entry_ns=102, engine_stats=dict(start_ns=100, elapsed_ns=4))
            with self.assertRaisesRegex(ValueError, 'outside native engine'):
                analysis.completed_row_clocks(raw, shard)
            analysis.completed_row_clocks(raw, dict(shard, native_entry_ns=101))

    def test_fixed64_uses_strict_contract(self):
        import fixed64_capacity
        with TemporaryDirectory() as blank:
            cells, report = analysis.reduce_campaign(Path(blank), fixed64_capacity)
        self.assertEqual(len(cells), 36)
        self.assertNotIn('operational_upper_rule', report)
        self.assertNotIn('operational_interval', report['modes']['direct'])
        self.assertNotIn('operational_upper_candidate', report['modes']['native']['grid'][0])

    def test_missing_inputs_emit_explicit_grid(self):
        with TemporaryDirectory() as scratch:
            cells, summary = analysis.reduce_campaign(Path(scratch))
        self.assertFalse(summary['campaign_verified'])
        self.assertIn('inputs.json', summary['campaign_error'])
        self.assertEqual(summary['cell_counts'], {'missing': 45})
        self.assertTrue(all(c['status'] == 'missing' for c in cells))


if __name__ == '__main__':
    unittest.main()

"""Offline compile, schedule, capture and admission checks for the prefault study."""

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

import port_counters as ports
import prefault_capacity as study

NS = study.NS
START = study.base.LAUNCH_AT - 1000


class SmallCase(study.Case):
    @property
    def port(self):
        return 42700 + (3 if self.arm == 'B' else 0) + self.rep


# Exercise the generated C implementation without opening a socket. The public
# entry point must reject late prep before it can try using the supplied fd.
C_CHECK = r"""
#include <assert.h>
#include <pthread.h>

struct peer {
    struct wr_phase_stats stats;
    uint32_t shard;
    int cpu;
    struct wr_prefault_gate *gate;
    struct wr_prefault_proof proof;
};

static void *prepare_peer(void *arg)
{
    struct peer *peer = arg;
    struct phase phase = {.stats = &peer->stats, .frame_size = 32, .shards = 2,
                          .shard_id = peer->shard};
    unsigned char frames[32];
    uint32_t indices[1];
    assert(wr_prepare_ring(&phase, frames, indices, 1, 1, peer->cpu, peer->gate, &peer->proof));
    return NULL;
}

int main(void)
{
#ifdef __linux__
    cpu_set_t affinity;
    CPU_ZERO(&affinity);
    CPU_SET(sched_getcpu(), &affinity);
    assert(sched_setaffinity(0, sizeof affinity, &affinity) == 0);
#endif
    int cpu = wr_prefault_cpu();
    size_t page = (size_t)sysconf(_SC_PAGESIZE);
    void *storage = NULL;
    assert(posix_memalign(&storage, page, page * 5) == 0);
    unsigned char *bytes = storage;
    unsigned char *frames = bytes + 13;
    uint32_t *indices = (uint32_t *)(bytes + page * 4 - 4);
    struct wr_phase_stats stats = {0};
    struct phase phase = {.stats = &stats, .frame_size = page, .shards = 1};
    struct wr_prefault_gate gate;
    struct wr_prefault_proof proof;
    uint64_t now;
    for (unsigned arm = 0; arm <= 1; ++arm) {
        wr_prefault_init(&gate);
        memset(bytes, 0x7b, 5 * page);
        assert(read_clock(&phase, CLOCK_MONOTONIC_RAW, &now));
        stats.start_ns = now + NS_PER_SECOND;
        assert(wr_prepare_ring(&phase, frames, indices, 2, arm, cpu, &gate, &proof));
        assert(proof.epoch_ns == stats.start_ns && proof.cpu == cpu && proof.arm == arm);
        assert(now <= proof.finished_ns && proof.finished_ns <= proof.cleared_ns
               && proof.cleared_ns < proof.epoch_ns);
        assert(proof.frame_bytes == 2 * page && proof.index_bytes == 8);
        assert(proof.frame_writes == arm * 4 && proof.index_writes == arm * 3);
        for (size_t i = 0; i < page * 5; ++i) {
            bool target = i == 13 || i == page || i == 2 * page || i == 2 * page + 12
                || i == 4 * page - 4 || i == 4 * page || i == 4 * page + 3;
            assert(bytes[i] == (target && arm == 1 ? 0 : 0x7b));
        }
    }

    wr_prefault_init(&gate);
    assert(read_clock(&phase, CLOCK_MONOTONIC_RAW, &now));
    struct peer peers[2];
    pthread_t workers[2];
    for (uint32_t i = 0; i < 2; ++i) {
        peers[i] = (struct peer){.stats = {.start_ns = now + NS_PER_SECOND},
                                 .shard = i, .cpu = cpu, .gate = &gate};
        assert(pthread_create(&workers[i], NULL, prepare_peer, &peers[i]) == 0);
    }
    for (uint32_t i = 0; i < 2; ++i)
        assert(pthread_join(workers[i], NULL) == 0);
    assert(peers[0].proof.cleared_ns > now
           && peers[0].proof.cleared_ns == peers[1].proof.cleared_ns);

    wr_prefault_init(&gate);
    phase.shards = 2;
    assert(read_clock(&phase, CLOCK_MONOTONIC_RAW, &now));
    stats.start_ns = now + 5 * NS_PER_MILLISECOND;
    assert(!wr_prepare_ring(&phase, frames, indices, 2, 0, cpu, &gate, &proof));
    assert(proof.cleared_ns == 0 && stats.system_errno == ETIMEDOUT);

    wr_prefault_init(&gate);
    phase.shards = 1;
    stats.start_ns = now + NS_PER_SECOND;
    assert(!wr_prepare_ring(&phase, frames, indices, 2, 0, cpu + 1, &gate, &proof));
    assert(proof.cleared_ns == 0 && atomic_load(&gate.ready) == 0);

    wr_prefault_init(&gate);
    const int fds[] = {0};
    struct wr_row row = {0};
    assert(wr_run_shard(fds, 1, 4096, 1, 0, MAX_REQUESTS + 1, NS_PER_SECOND,
                        now, 0, 1, &row, &stats, 1, cpu, &gate, &proof) == -1);
    assert(wr_run_shard(fds, 1, 4096, 1, 0, 1, NS_PER_SECOND,
                        now, 0, 1, &row, &stats, 1, cpu, &gate, &proof) == 1);
    assert(stats.system_errno == ETIMEDOUT && row.release_ns == 0 && row.status == 0);
    free(storage);
    return 0;
}
"""


class StudyChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files, cls.expected, cls.source = study.generator()
        cls.base = study.base
        cls.hosts = cls.base.run_case.hosts
        cls.vanilla = cls.base.load(cls.base.FROZEN['client-stage.json'])
        cls.identity = cls.base.load(cls.base.FROZEN['identity-final.json'])
        cls.auditors = study.deep.private_auditors()
        cls.context = {role: dict(uid=1000, cwd='/users/echo') for role in cls.base.ROLES}
        cls.build = dict(boot=cls.hosts['client']['boot'], library='a' * 64,
                         compiled_cap=study.CAP, library_build=cls.expected)
        cls.stage = study.deep.stage_fields(cls.hosts['client'], cls.files, cls.build,
                                           study.digest(study.canonical(cls.build)), cls.vanilla)
        cls.frozen = study.plan(cls.files, study.admissions(cls.files, cls.source))

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='check-prefault-capacity-')
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name)

    def write(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(study.canonical(data))

    def test_compiled_ring_and_receipt(self):
        for name, data in self.files.items():
            destination = self.tmp / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
        builder = self.tmp / 'sharded/build_engine.py'
        library = self.tmp / study.deep.LIBRARY
        subprocess.run([sys.executable, '-B', str(builder), str(builder.parent / 'source'),
                        str(library)], check=True, timeout=65)
        so = ctypes.CDLL(str(library))
        so.wr_shard_outstanding_bytes.restype = ctypes.c_uint32
        so.wr_prefault_count_limit.restype = ctypes.c_uint32
        so.wr_shard_build_info.restype = ctypes.c_char_p
        expected = dict(self.expected)
        if sys.platform == 'darwin':
            expected.update(platform='darwin', compiler_flags=expected['compiler_flags'][:5] + ['-dynamiclib'])
        self.assertEqual(json.loads(so.wr_shard_build_info()), expected)
        self.assertEqual(so.wr_prefault_count_limit(), 4_000_000)
        self.assertEqual(so.wr_shard_outstanding_bytes(), 16 << 20)

        client = runpy.run_path(str(self.tmp / 'sharded/client.py'))
        echo = client['_load_helpers'](self.tmp / 'bench')[1]
        engine, build = client['bind_engine'](library, echo)
        self.assertEqual(build, expected)
        self.assertIsNot(engine.new_gate(), engine.new_gate())
        compiled = runpy.run_path(str(builder))
        source, header = compiled['_engine_sources'](builder.parent / 'source')
        marker = '    while (now < stats->start_ns) {'
        pinned_wait = source[source.index(marker):].split('\n    }',1)[0]
        source, header = compiled['timed_source'](source, header)
        observed_wait = source[source.index(marker):].split('\n    }',1)[0]
        self.assertEqual(observed_wait, pinned_wait.replace('CLOCK_MONOTONIC','CLOCK_MONOTONIC_RAW'))
        (self.tmp / 'phase_engine.h').write_text(header)
        (self.tmp / 'fixture.c').write_text(source + C_CHECK)
        target = self.tmp / 'fixture'
        subprocess.run(['cc', *expected['compiler_flags'][:5], '-pthread', str(self.tmp / 'fixture.c'),
                        '-o', str(target)], check=True, timeout=30)
        subprocess.run([str(target)], check=True, timeout=10)

    def test_plan_stage_and_trial_receipts(self):
        cases = self.frozen['cases']
        self.assertEqual([c['arm'] for c in cases[:6]], list('ABBAAB'))
        self.assertEqual([c['rate'] for c in cases[:9]], [520000] * 6 + [500000] * 3)
        self.assertEqual([(c['mode'], c['rate']) for c in cases[9:17]], [
            ('direct', 400000), ('native', 400000), ('direct', 416000), ('native', 416000),
            ('native', 416000), ('direct', 416000), ('native', 400000), ('direct', 400000),
        ])
        self.assertEqual(self.frozen['reserve_rate'], {'400000': 500000, '416000': 520000})
        self.assertEqual(len({c['port'] for c in cases}), 21)
        self.assertEqual(self.frozen['count_limits'], dict(phase=4000000, total=5000000))
        self.assertEqual(self.frozen['source_sha256']['extensions/sharded/deeper_capacity.py'], study.PIN)
        self.assertEqual(cases[0]['admission']['rows_per_shard'], [130000, 325000])

        self.assertIn('/echo-prefault-generator/', self.stage['prefix'])
        host = self.hosts['client']
        sidecar = self.tmp / 'sidecar.json'
        with self.assertRaises(FileNotFoundError):
            study.deep.validate_stage(self.stage, sidecar, host, self.files, self.expected, self.vanilla)
        self.write(sidecar, self.build)
        study.deep.validate_stage(self.stage, sidecar, host, self.files, self.expected, self.vanilla)
        with self.assertRaisesRegex(ValueError, 'stage receipt'):
            study.deep.validate_stage({**self.stage, 'prefix': '/wrong'}, sidecar, host,
                                      self.files, self.expected, self.vanilla)
        root = self.tmp / 'study'
        study.deep.campaign_inputs(root, self.files, self.frozen, initialize=True)
        self.write(root / 'client-stage.json', self.stage)
        self.write(root / 'generator' / study.deep.SIDECAR, self.build)
        stage = study.deep.load_stage(root, host, self.files, self.expected, self.vanilla)
        rows = study.observed_rows(root, self.hosts, self.identity, stage)
        _, decision = study.report(root, self.frozen, rows)
        self.assertEqual([row['status'] for row in rows], ['unstarted'] * 21)
        self.assertEqual((decision['controls'], decision['junction']), ('no-go', 'no-go'))
        (root / 'fixed-plan.json').write_bytes(study.canonical({**self.frozen, 'active': 32}))
        with self.assertRaisesRegex(ValueError, 'pinned input differs'):
            study.deep.campaign_inputs(root, self.files, self.frozen)

        seq, case = study.CASES[1]
        trial = self.intent(case, seq)
        self.assertEqual(trial['client_argv'][-2:], ['--prefault-arm', 'B'])
        self.assertEqual(trial['admission'], cases[1]['admission'])
        self.assertEqual(trial['server_argv'], self.base.commands(
            case, self.hosts, trial['remote'], None, self.context['server']['uid'])['server'])
        self.assertTrue(trial['remote']['client'].split('/')[-2] == 'echo-prefault')
        trial['client_argv'][-1] = 'A'
        with self.assertRaisesRegex(ValueError, 'argv drift'):
            study.deep.check_intent(case, seq, trial, self.hosts, self.identity, self.stage, self.tmp)

    def intent(self, case, seq, *, started=START):
        stamp = int((started - 10) * NS)
        self.write(self.tmp / f'client-placement-{stamp}-00112233.json',
                   dict(firmware=self.stage['firmware'], topology=self.stage['placement']))
        return study.deep.trial_record(case, seq, self.hosts, self.identity, self.stage,
                                       self.context, None, f'fab1{seq:028x}', started, self.tmp)

    def raw_fixture(self, case, trial, capture, *, ring=False, pacing=False):
        raw = capture / 'client/raw'
        raw.mkdir(parents=True)
        config = dict(host='10.10.1.1', port=case.port, size=4096, rate=case.rate, registered=256,
                      active=64, warmup=trial['warmup'], count=trial['count'], shards=8,
                      cpus=list(range(2, 10)), drain_seconds=4, drain_ns=4 * NS,
                      max_outstanding_bytes_per_connection=study.CAP, page_size=4096,
                      prefault_arm=case.arm, epoch_lead_ns=NS, bench_dir=self.stage['prefix'] + '/bench',
                      library=self.stage['prefix'] + '/' + study.deep.LIBRARY,
                      output=trial['remote']['client'] + '/raw')
        stage_keys = dict(library='library', producer='client.py', fast_client='fast_client.py',
                          echo_client='echo_client.py')
        meta = dict(generator='sharded-spin-poll', config=config, complete=not ring,
                    control_complete=not ring, errors=['overload'] if ring else [],
                    raw_rows={'clock': study.CLOCK}, phases=[], workers=[],
                    environment=dict(platform='linux', socketpair_fixture=False),
                    hashes={**{k + '_sha256': self.stage[v] for k, v in stage_keys.items()},
                            'library_build': self.expected})
        for name, epoch, count, first in (('warmup', 3 * NS, trial['warmup'], 0),
                                          ('measure', 7 * NS, trial['count'], trial['warmup'])):
            began = not ring or name == 'warmup'
            phase = dict(name=name, count=count, first_global_id=first, shards=[],
                         announced_ns=epoch - NS if began else None, epoch_ns=epoch if began else None,
                         last_intended_ns=epoch + (count - 1) * NS // case.rate if began else None,
                         grid_end_exclusive_ns=epoch + count * NS // case.rate if began else None,
                         all_workers_done_ns=epoch + count * NS // case.rate if began else None,
                         deadline_ns=epoch + (count - 1) * NS // case.rate + 4 * NS if began else None)
            for k in range(8):
                placement = dict(cpu=k + 2, affinity=[k + 2])
                if name == 'warmup':
                    meta['workers'].append(dict(shard_id=k, requested_cpu=k + 2, native_thread_id=k + 100,
                                                startup_error=None, startup_placement=placement,
                                                connection_indices=list(range(k, 64, 8))))
                proofs = dict(epoch_ns=epoch, finished_ns=epoch - NS // 2, cleared_ns=epoch - NS // 4,
                              page_size=4096, cpu=k + 2, shard=k, arm=int(case.arm == 'B'))
                for label, width in (('frame', 4096), ('index', 4)):
                    length = study.slots_per_shard(count) * width
                    proofs.update({label + '_bytes': length, label + '_offset': 16,
                                   label + '_writes': study.written_bytes(length, 4096, 16)
                                   if case.arm == 'B' else 0})
                indices = list(range(k, count, 8))
                overflow = ring and name == 'warmup' and k == 0
                status = (2 if overflow else 1) if began else 0
                delay = 3_000 if pacing and name == 'measure' else 0
                elapsed = indices[-1] * NS // case.rate + delay
                body = b''
                for index in indices:
                    at = epoch + index * NS // case.rate + delay
                    body += struct.pack('<QQQII', at, at, at, 4096, status) if began else bytes(32)
                filename = f'{name}-shard-{k}.bin'
                (raw / filename).write_bytes(body)
                phase['shards'].append(dict(file=filename, sha256=study.digest(body), shard_id=k,
                    result=int(overflow) if began else None, malformed_ok_rows=0,
                    first_phase_index=k, phase_index_stride=8,
                    preparation=proofs, placement_before=placement, placement_after=placement,
                    **(dict(native_entry_ns=epoch - NS + 10, native_return_ns=epoch + elapsed + 10,
                            monotonic_entry_ns=100 * NS + epoch - NS,
                            monotonic_return_ns=100 * NS + epoch + elapsed + 20) if began else {}),
                    status_counts={'overload' if overflow else 'ok': len(indices)} if began else {},
                    engine_stats=dict(start_ns=epoch, elapsed_ns=elapsed, high_water=1,
                                      error_status=2 if overflow else 0)))
            meta['phases'].append(phase)
        self.write(raw / 'metadata.json', meta)
        workers = []
        for idx in range(64):
            warm, measured = ((trial[key] + 63 - idx) // 64 for key in ('warmup', 'count'))
            workers.append(dict(connection=idx, warmup_frames=warm, measured_frames=measured,
                                expected_bytes=(warm + measured) * 4096, echoed_bytes=(warm + measured) * 4096,
                                error=None, exit_code=0, assigned_cpu=2 + idx % 8, actual_affinity=[2 + idx % 8]))
        peer = dict(complete=True, errors=[], client_eof_verified=True, workers=workers,
                    config=dict(bind='10.10.1.1', port=case.port, listening_port=case.port,
                                registered=256, active=64, size=4096, warmup=trial['warmup'],
                                count=trial['count'], worker_cpus=list(range(2, 10)), require_peer_eof=True))
        self.write(capture / 'server/peer/summary.json', peer)
        return meta

    def seal(self, trial, capture, *, ring=False, client_arg_drift=False):
        started = trial['started']
        folder = capture.parent
        self.write(folder / 'intent.json', trial)
        self.write(folder / 'client-exit.json', int(ring))
        self.write(folder / 'server-exit.json', 0)
        self.write(folder / 'client-stage.json', self.stage)
        mirrors, seals = {}, {}
        for i, role in enumerate(self.base.ROLES):
            role_root = capture / role
            (role_root / '.sealed').touch()
            argv = trial[role + '_argv']
            if client_arg_drift and role == 'client':
                argv = [*argv[:-1], 'A']
            self.write(role_root / '.launch.json', dict(boot=self.hosts[role]['boot'], time=started + 1 + i,
                cgroup='0::/system.slice/' + trial['unit'], files=trial['deployment_sha256'][role],
                monotonic_ns=(100 + i) * NS, argv=argv))
            archive = capture / (role + '.tar.gz')
            with tarfile.open(archive, 'w:gz') as stream:
                stream.add(role_root, arcname='.')
            mirrors[role] = self.base.sha(archive)
            self.write(capture / (role + '-remote-sha256.json'), self.auditors['inventory'](archive))
            seals[role] = dict(exists=True, unit_empty=True, boot=self.hosts[role]['boot'],
                               unit=trial['unit'], monotonic_ns=113 * NS)
        self.write(folder / 'server-seal.json', seals['server'])
        self.write(capture / 'trial.json', dict(**trial, mirrors=mirrors, client_exit=int(ring), server_exit=0))
        self.write(folder / 'closed.json', dict(capture=capture.name, mirrors=mirrors,
                                               sealed=seals, finished=started + 40))

    def physical(self, folder, *, started=START):
        for after in (False, True):
            label = 'after' if after else 'before'
            cpu_probes, wire = {}, {}
            for role, host in self.hosts.items():
                pin = ports._pin(host)
                cpu_probes[role] = dict(time=started + (30 if after else -2), boot=host['boot'],
                    timer='ActiveState=active\nSubState=waiting\nTriggers=' + self.base.TIMER + '.service',
                    guard='Restart=on-failure /run/junction-dec02-extra-329924/host-lifecycle.py clean '
                          '/run/junction-dec02-extra-329924/placement.json ' + role,
                    cgroup_v2=True, busy=[], bdf=host['bdf'], mac=host['data_mac'], speed=25000, mtu=1500,
                    carrier='1', addresses=[[host['ipv4'], 24]], counters={'rx_errors': 0},
                    route=[dict(dev=host['logical_interface'], prefsrc=host['ipv4'])])
                ethtool = dict.fromkeys(ports._ETHTOOL_COUNTERS, 0)
                if after:
                    for direction in ('rx', 'tx'):
                        ethtool[f'{direction}_bytes_phy'] = 409600
                        ethtool[f'{direction}_packets_phy'] = 100
                end = (115 if after else 99) * NS
                wire[role] = dict(identity={**pin, 'ifindex': 3, 'speed_mbps': 25000, 'carrier_changes': 0,
                                  'device_path': '/sys/devices/pci0000:40/0000:41:00.0',
                                  'device_link': '../..'}, commands=ports._commands(pin['interface']),
                                  start_ns=end - NS // 8, end_ns=end, ethtool=ethtool,
                                  netdev=dict.fromkeys(ports._NETDEV_COUNTERS, 0))
            self.write(folder / (label + '.json'), cpu_probes)
            self.write(folder / ('ports-' + label + '.json'), wire)

    def test_sealed_raw_replay_and_failure_modes(self):
        case = SmallCase('linux', 4096, 64, 1, 'B')
        with patch.object(study.deep, 'CASES', ((1, case),)):
            trial = self.intent(case, 1)
            folder = self.tmp / case.ident
            capture = folder / ('capture-' + 'f' * 32)
            meta = self.raw_fixture(case, trial, capture)
            raw = capture / 'client/raw'
            self.seal(trial, capture)
            self.physical(folder)

            def replay():
                return study.replay_trial(self.tmp, case, 1, self.hosts, self.identity,
                                          self.stage, self.auditors)

            row = replay()
            self.assertEqual(row['status'], 'sustained', row)
            self.assertTrue(study.qualified(row))
            self.assertEqual(row['phase_counts']['measure'][0]['first_half_second'],
                             dict(scheduled=4, released=4, over_250us=0, p99_ns=0))
            closed_path = folder / 'closed.json'
            closure = self.base.load(closed_path)
            early = copy.deepcopy(closure)
            # The first seven shards have returned, but the last shard is still running.
            returns = [shard['monotonic_return_ns'] for shard in meta['phases'][1]['shards']]
            early['sealed']['client']['monotonic_ns'] = (returns[-2] + returns[-1]) // 2
            self.write(closed_path, early)
            row = replay()
            self.assertEqual(row['status'], 'evidence_failed')
            self.assertIn('measure shard 7', row['evidence_error']['message'])
            self.assertFalse(row['raw_evidence_verified'])
            self.assertFalse(study.qualified(row))
            self.write(closed_path, closure)

            variants = (
                ('missing witness', lambda p: p.pop('preparation')),
                ('late witness', lambda p: p['preparation'].update(cleared_ns=p['preparation']['epoch_ns'])),
                ('wrong pages', lambda p: p['preparation'].update(frame_writes=1)),
                ('wrong allocated byte count', lambda p: p['preparation'].update(index_bytes=1)),
                ('wrong effective CPU', lambda p: p['preparation'].update(cpu=9)),
                ('wrong treatment', lambda p: p['preparation'].update(arm=0)),
            )
            for name, mutate in variants:
                with self.subTest(name=name):
                    altered = copy.deepcopy(meta)
                    mutate(altered['phases'][0]['shards'][0])
                    self.write(raw / 'metadata.json', altered)
                    self.seal(trial, capture)
                    row = replay()
                    self.assertEqual(row['status'], 'evidence_failed', row)
                    self.assertFalse(study.qualified(row))

            self.write(raw / 'metadata.json', meta)
            self.seal(trial, capture, client_arg_drift=True)
            self.assertIn('argv mismatch', replay()['evidence_error']['message'])
            self.seal(trial, capture)
            measured = raw / 'measure-shard-0.bin'
            data = measured.read_bytes()
            measured.write_bytes(bytes(len(data)))
            self.assertEqual(replay()['status'], 'evidence_failed')
            self.seal(trial, capture)
            self.assertEqual(replay()['status'], 'evidence_failed')
            measured.unlink()
            self.seal(trial, capture)
            self.assertEqual(replay()['status'], 'evidence_failed')
            measured.write_bytes(data)

            peer = capture / 'server/peer/summary.json'
            witness = self.base.load(peer)
            self.write(peer, {**witness, 'complete': False})
            self.seal(trial, capture)
            self.assertEqual(replay()['status'], 'reference_failed')
            self.write(peer, witness)
            self.seal(trial, capture)
            (folder / 'ports-after.json').unlink()
            self.assertEqual(replay()['status'], 'network_evidence')
            self.physical(folder)

            for path in raw.iterdir():
                path.unlink()
            raw.rmdir()
            self.raw_fixture(case, trial, capture, ring=True)
            self.seal(trial, capture, ring=True)
            row = replay()
            self.assertEqual(row['status'], 'warmup_ring_overflow', row)
            self.assertEqual(row['ring_overflow_shards'], {'warmup': [0], 'measure': []})
            self.assertFalse(study.qualified(row))

    def test_continuation_requires_all_control_raw_evidence(self):
        cases = tuple((seq, SmallCase('linux', 4096, 64, case.rep, case.arm))
                      for seq, case in study.CASES[:study.CONTROL_END])
        controls_b = [case for _, case in cases if case.arm == 'B']
        with (patch.object(study, 'CASES', cases), patch.object(study.deep, 'CASES', cases),
              patch.object(study, 'CONTROLS_B', controls_b)):
            for seq, case in cases:
                started = START + (seq - 1) * 50
                trial = self.intent(case, seq, started=started)
                folder = self.tmp / case.ident
                capture = folder / ('capture-' + f'{seq:032x}')
                ring = case.arm == 'A' and case.rep == 1
                pacing = case.arm == 'A' and case.rep == 2
                self.raw_fixture(case, trial, capture, ring=ring, pacing=pacing)
                self.seal(trial, capture, ring=ring)
                self.physical(folder, started=started)
                if case.arm == 'A' and case.rep == 3:
                    trial_a, capture_a = trial, capture

            self.write(self.tmp / 'fixed-plan.json', self.frozen)
            self.write(self.tmp / 'client-stage.json', self.stage)
            rows = study.observed_rows(self.tmp, self.hosts, self.identity, self.stage)
            self.assertEqual([row['status'] for row in rows],
                             ['warmup_ring_overflow', 'sustained', 'sustained',
                              'client_pacing', 'sustained', 'sustained'])
            self.assertTrue(all(row['raw_evidence_verified'] for row in rows))
            self.assertTrue(study.gate(rows, controls_b))
            admitted = rows[-1]['finished'] + 1
            with patch.object(study.time, 'time', return_value=admitted):
                self.assertIsNone(study.check_admission(self.tmp, rows, 'reserve', create=True))
                self.assertEqual(study.decision(rows, True, False)['controls'], 'go')

                missing = capture_a / 'client/raw/measure-shard-7.bin'
                missing.unlink()
                self.seal(trial_a, capture_a)
                rows = study.observed_rows(self.tmp, self.hosts, self.identity, self.stage)
                self.assertTrue(study.gate(rows, controls_b))
                self.assertTrue(rows[4]['closure_verified'])
                self.assertFalse(rows[4]['raw_evidence_verified'])
                self.assertEqual(rows[4]['status'], 'evidence_failed')
                self.assertEqual(study.decision(rows, True, False)['controls'], 'no-go')
                error = study.check_admission(self.tmp, rows, 'reserve', create=True)
                self.assertIsNotNone(error)
                self.assertIn(missing.name, error['message'])
                receipt = self.tmp / 'reserve-admission.json'
                receipt.unlink()
                self.assertEqual(study.check_admission(self.tmp, rows, 'reserve', create=True), error)
                self.assertFalse(receipt.exists())

    def test_branch_and_receipts_fail_closed(self):
        rows = []
        for seq, case in study.CASES:
            status = ('client_failed' if case.arm == 'A' else
                      'measured_adverse' if case.mode != 'linux' and case.rate == 416000 else 'sustained')
            good = status == 'sustained'
            rows.append(dict(id=case.ident, mode=case.mode, rate=case.rate, rep=case.rep, arm=case.arm,
                             status=status, valid=case.arm == 'B', sustainable=good, within_rate=good,
                             closure_verified=True, raw_evidence_verified=True,
                             complete=case.arm == 'B', network_clean=True,
                             physical_clean=True, timely=True, adverse=status == 'measured_adverse',
                             interior_shortfall_streak=2, started=START + seq * 30,
                             finished=START + seq * 30 + 20))
            folder = self.tmp / case.ident
            self.write(folder / 'intent.json', dict(started=rows[-1]['started'], token=f'{seq:032x}'))
            self.write(folder / 'closed.json', dict(finished=rows[-1]['finished']))
        study.ledger(self.tmp, rows)
        self.assertEqual(study.decision(rows, False, False)['controls'], 'go')
        self.assertIsNone(study.decision(rows, False, False)['arms']['direct']['lower'])
        for kind, end in (('reserve', study.CONTROL_END), ('junction', study.RESERVE_END)):
            self.write(self.tmp / 'fixed-plan.json', self.frozen)
            self.write(self.tmp / 'client-stage.json', self.stage)
            self.assertIsNotNone(study.check_admission(self.tmp, rows, kind))
            admitted = rows[end - 1]['finished'] + 1
            with patch.object(study.time, 'time', return_value=admitted):
                self.assertIsNone(study.check_admission(self.tmp, rows, kind, create=True))
            self.assertIsNone(study.check_admission(self.tmp, rows, kind))

        report = study.decision(rows, True, True)
        self.assertEqual((report['arms']['direct']['lower'], report['arms']['direct']['upper']),
                         (400000, 416000))
        bad_b = copy.deepcopy(rows)
        bad_b[1]['status'] = 'client_pacing'
        self.assertEqual(study.decision(bad_b, True, True)['controls'], 'no-go')
        self.assertIsNotNone(study.check_admission(self.tmp, bad_b, 'reserve'))
        bad_reserve = copy.deepcopy(rows)
        bad_reserve[6]['physical_clean'] = False
        self.assertEqual(study.decision(bad_reserve, True, True)['junction'], 'no-go')
        self.assertIsNotNone(study.check_admission(self.tmp, bad_reserve, 'junction'))
        bad_closed = copy.deepcopy(rows)
        bad_closed[0].pop('closure_verified')
        self.assertIsNotNone(study.check_admission(self.tmp, bad_closed, 'reserve'))
        self.assertEqual(study.decision(bad_closed, True, True)['controls'], 'no-go')
        overflow = copy.deepcopy(rows)
        overflow[11]['status'] = 'measured_ring_overflow'
        self.assertIsNone(study.decision(overflow, True, True)['arms']['direct']['upper'])
        closed = self.tmp / rows[0]['id'] / 'closed.json'
        self.write(closed, dict(finished=rows[0]['finished'] + 1))
        self.assertIn('receipt mismatch', study.check_admission(self.tmp, rows, 'reserve')['message'])
        receipt = self.tmp / 'reserve-admission.json'
        self.write(receipt, {**self.base.load(receipt), 'admitted_at': study.base.LAUNCH_AT})
        self.assertIsNotNone(study.check_admission(self.tmp, rows, 'reserve'))


if __name__ == '__main__':
    unittest.main(verbosity=2)

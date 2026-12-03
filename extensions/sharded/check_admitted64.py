"""Host-free admission, identity and raw replay checks for the 64-byte study."""

import base64
import copy
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True

import admitted64 as admitted

study = admitted.study
NS = 10**9
STARTED = study.base.LAUNCH_AT - 600


def linux_elf_fixture(receipt, *, gnu_hash=True):
    """A tiny x86-64 shared object for offline replay tests on either OS."""
    data = bytearray(64 + 2 * 56)

    def append(contents):
        data.extend(b'\0' * (-len(data) % 8))
        offset = len(data)
        data.extend(contents)
        return offset, len(contents)

    rodata = append(receipt)
    # Three exported functions return a rejection, the receipt and the cap.
    text_addr = len(data) + (-len(data) % 8)
    code = (b'\xb8\xff\xff\xff\xff\xc3' + b'\x48\x8d\x05'
            + struct.pack('<i', rodata[0] - (text_addr + 13)) + b'\xc3'
            + b'\xb8' + struct.pack('<I', 16 << 20) + b'\xc3')
    text = append(code)
    names = (b'wr_run_shard\0', b'wr_shard_build_info\0', b'wr_shard_outstanding_bytes\0')
    strings = append(b'\0' + b''.join(names))
    symbols = bytearray(24)
    name_offset = 1
    for name, offset, length in zip(names, (0, 6, 14), (6, 8, 6), strict=True):
        symbols.extend(struct.pack('<IBBHQQ', name_offset, 0x12, 0, 1, text[0] + offset, length))
        name_offset += len(name)
    dynsym = append(symbols)
    # Both formats use one bucket containing the three definitions.
    if gnu_hash:
        hash_table = append(struct.pack('<4IQ4I', 1, 1, 1, 5, 0x4300000000180080,
                                        1, 0xcff43fd2, 0x408570f8, 0xa2de2f15))
        hash_tag, hash_section, hash_entsize = 0x6ffffef5, 0x6ffffff6, 0
    else:
        hash_table = append(struct.pack('<7I', 1, 4, 1, 0, 2, 3, 0))
        hash_tag, hash_section, hash_entsize = 4, 5, 4
    tags = [(hash_tag, hash_table[0]), (5, strings[0]), (6, dynsym[0]),
            (10, strings[1]), (11, 24), (0, 0)]
    dynamic = append(b''.join(struct.pack('<qQ', *tag) for tag in tags))
    sections = bytearray(64)
    for kind, flags, (offset, length), link, info, entsize in (
            (1, 6, text, 0, 0, 0), (1, 2, rodata, 0, 0, 0),
            (3, 2, strings, 0, 0, 0), (11, 2, dynsym, 3, 1, 24),
            (hash_section, 2, hash_table, 4, 0, hash_entsize), (6, 3, dynamic, 3, 0, 16)):
        sections.extend(struct.pack('<IIQQQQIIQQ', 0, kind, flags, offset, offset, length,
                                    link, info, 8, entsize))
    shoff, _ = append(sections)
    struct.pack_into('<16sHHIQQQIHHHHHH', data, 0, b'\x7fELF\x02\x01\x01', 3, 62, 1, 0,
                     64, shoff, 0, 64, 56, 2, 64, len(sections) // 64, 0)
    struct.pack_into('<IIQQQQQQ', data, 64, 1, 7, 0, 0, 0, shoff, shoff, 4096)
    offset, size = dynamic
    struct.pack_into('<IIQQQQQQ', data, 120, 2, 6, offset, offset, offset, size, size, 8)
    return bytes(data)


class AdmissionChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files, cls.deep, cls.expected = admitted.derive_generator()
        cls.hosts = study.base.run_case.hosts
        cls.identity = study.base.load(study.base.FROZEN['identity-final.json'])
        cls.vanilla = study.base.load(study.base.FROZEN['client-stage.json'])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='check-admitted64-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

        # Managed snapshots can omit this operational helper. Only the offline
        # tests substitute fixture bytes and pin them. The campaign requires the
        # original bytes, including when it is asked to replay in this checkout.
        operator = 'artifacts/extension-2026-12-02/operations/host-command.py'
        path = study.REPO / operator
        if not path.is_file():
            with self.assertRaisesRegex(FileNotFoundError, 'host-command.py'):
                study.plan(self.files)
            fixture = b'# Offline host-command source pin fixture\n'
            read_bytes = Path.read_bytes

            def read_fixture(source):
                return fixture if source == path else read_bytes(source)

            self.enterContext(patch.dict(study.LIVE_PINS, {operator: study.digest(fixture)}))
            self.enterContext(patch.object(Path, 'read_bytes', read_fixture))

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(study.canonical(value))

    def stage_fixture(self, data=None):
        # The actual derived engine and its admission limits are tested separately.
        receipt = json.dumps(self.expected, sort_keys=True).encode() + b'\0'
        if data is None:
            data = linux_elf_fixture(receipt)
        host = self.hosts['client']
        build = dict(boot=host['boot'], library=study.digest(data), compiled_cap=study.CAP,
                     library_build=self.expected)
        stage = study.stage_fields(host, self.files, build, study.digest(study.canonical(build)),
                                   self.vanilla)
        return stage, dict(admission=dict(library_sha256=stage['library'], report=admitted.expected_admission()),
                           library_bytes=base64.b64encode(data).decode())

    def test_actual_parser_and_compiled_admission(self):
        witness = admitted.preflight(self.hosts, self.files, self.expected)
        self.assertEqual(len(witness['cases']), 27)
        self.assertEqual(witness['native_rejected'], [[4500001, 1], [4500008, 8]])
        self.assertEqual(witness['python_rejected'], [[0, 4500001], [1800001, 4500000]])
        largest = [row for row in witness['cases'] if row['total'] == 6300000]
        self.assertEqual(len(largest), 3)
        self.assertTrue(all(row['measure'] == [4500000, 562500] for row in largest))

    def test_exact_derivation_and_previous_compiled_limit(self):
        deep_files, deep = admitted.original_generator()
        self.assertEqual(self.deep, deep)
        p = 'sharded/source/phase_engine.c'
        self.assertEqual(self.files[p].replace(b'MAX_REQUESTS = 4500000', b'MAX_REQUESTS = 4000000'),
                         deep_files[p])
        p = 'bench/fast_client.py'
        self.assertEqual(self.files[p].replace(b'4_500_000', b'4_000_000').replace(b'6_300_000', b'5_000_000'),
                         deep_files[p])
        for path in ('sharded/source/phase_engine.h', 'bench/echo_client.py'):
            self.assertEqual(self.files[path], deep_files[path])
        for path, data in deep_files.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        subprocess.run([sys.executable, '-I', '-B', str(self.root / 'sharded/build_engine.py'),
                        str(self.root / 'sharded/source'), str(self.root / study.LIBRARY)],
                       check=True, timeout=65)
        previous_limit = '''
import ctypes, errno, runpy, sys
from pathlib import Path
root = Path(sys.argv[1])
client = runpy.run_path(str(root / 'sharded/client.py'))
_, fast = client['_load_helpers'](root / 'bench')
run, _ = client['bind_engine'](root / 'sharded/libshard.so', fast)
fds = (ctypes.c_int * 8)(*([0] * 8))
row, stats = fast.Row(), fast.PhaseStats()
for count, want in [(4000000, 1), (4000008, -1), (4500000, -1)]:
    stats.start_ns = 7
    actual = run(fds, 64, 64, 900000, 0, count, 4_000_000_000, 1 << 62, 0, 8,
                 ctypes.byref(row), ctypes.byref(stats))
    if (actual != want or stats.start_ns != (1 << 62 if want == 1 else 7)
            or (want == 1 and stats.system_errno != errno.EINVAL)):
        raise ValueError(f'old engine count {count}: got {actual}, expected {want}')
'''
        subprocess.run([sys.executable, '-I', '-B', '-c', previous_limit, str(self.root)],
                       check=True, timeout=20)

    def test_fixed_order_and_server_commands(self):
        cases = list(study.schedule())
        self.assertEqual(len({case.ident for case in cases}), 27)
        self.assertEqual(sorted(case.port for case in cases), list(range(43301, 43328)))
        self.assertEqual([case.rate for case in cases[:9]],
                         [900000, 800000, 700000, 700000, 800000, 900000, 900000, 800000, 700000])
        self.assertTrue(all(case.mode == 'linux' for case in cases[:9]))
        self.assertEqual([(case.mode, case.rate) for case in cases[9:27]], [
            ('direct', 560000), ('native', 560000), ('direct', 640000), ('native', 640000),
            ('direct', 720000), ('native', 720000), ('native', 720000), ('direct', 720000),
            ('native', 640000), ('direct', 640000), ('native', 560000), ('direct', 560000),
            ('direct', 560000), ('native', 560000), ('direct', 640000), ('native', 640000),
            ('direct', 720000), ('native', 720000),
        ])
        plan = study.plan(self.files)
        self.assertEqual(plan['frames_per_connection'], 262144)
        self.assertEqual(plan['generator']['original_16mib_build'], self.deep)
        self.assertEqual(plan['generator']['admitted_build'], self.expected)
        stage, _ = self.stage_fixture()
        for seq, (case, (ident, argv)) in enumerate(zip(cases, admitted.probe_commands(self.hosts)), 1):
            intent = self.intent(case, seq, stage)
            self.assertEqual((intent['ident'], intent['size']), (ident, 64))
            original = study.base.commands(case, self.hosts, intent['remote'],
                                           99 if case.mode != 'linux' else None, 1000)
            self.assertEqual(intent['server_argv'], original['server'])
            actual = intent['client_argv'][intent['client_argv'].index('--host'):]
            for option in ('--output', '--library', '--bench-dir'):
                i = argv.index(option) + 1
                argv[i] = actual[i]
            self.assertEqual(actual, argv)
            self.assertTrue(all('/echo-admitted64/' in path for path in intent['remote'].values()))
            self.assertIn('/echo-admitted64-generator/', stage['prefix'])
            self.assertEqual(intent['source_sha256']['extensions/sharded/count-limit-64.md'],
                             admitted.METHOD_SHA)
            self.assertEqual(intent['unit'], 'junction-echo-max-' + 'a' * 32 + '.service')
        with self.assertRaisesRegex(ValueError, 'cutoff'):
            self.intent(cases[0], 1, stage, started=study.base.LAUNCH_AT)

    def intent(self, case, seq, stage, *, started=STARTED):
        placement = self.root / f'client-placement-{int((STARTED - 10) * NS)}-00112233.json'
        self.write(placement, dict(firmware=stage['firmware'], topology=stage['placement']))
        context = {role: dict(uid=1000, cwd='/users/jahnke') for role in study.base.ROLES}
        scheduler = None if case.mode == 'linux' else dict(pid=99, boot=self.hosts['server']['boot'])
        return study.trial_record(case, seq, self.hosts, self.identity, stage, context, scheduler,
                                  'a' * 32, started, self.root)

    def test_stage_and_offline_replay_fail_closed(self):
        root = self.root / 'campaign'
        study.campaign_inputs(root, self.files, initialize=True)
        stage, built = self.stage_fixture()
        sidecar = root / 'generator' / study.SIDECAR
        self.write(sidecar, stage['build'])
        self.write(root / 'client-stage.json', stage)
        with self.assertRaisesRegex(ValueError, 'remote admission'):
            admitted.archive_staged_build(root, self.files, stage, {**built, 'admission': {}})
        false_library = {**built['admission'], 'library_sha256': '0' * 64}
        with self.assertRaisesRegex(ValueError, 'remote admission'):
            admitted.archive_staged_build(root, self.files, stage, {**built, 'admission': false_library})
        admitted.archive_staged_build(root, self.files, stage, built)

        def replay():
            with patch.object(study.base.run_case, 'get', side_effect=AssertionError('offline replay')):
                return study.replay(root, self.files, self.expected)

        output = replay()
        self.assertEqual(replay(), output)
        summary = study.base.load(output / 'summary.json')
        self.assertEqual(summary['status_counts'], {'unstarted': 27})
        self.assertEqual(summary['plan']['compiled_sender'], stage['library'])
        witness = root / admitted.ADMISSION_RECORD
        self.assertEqual(study.base.load(witness), built['admission'])
        self.assertEqual(summary['plan']['remote_admission_sha256'], study.base.sha(witness))
        sources = summary['plan']['source_sha256']
        self.assertEqual(sources['extensions/sharded/admitted64.py'], study.base.sha(admitted.WRAPPER))
        self.assertEqual(sources['extensions/sharded/count-limit-64.md'], admitted.METHOD_SHA)
        self.assertEqual(sources['extensions/sharded/deeper_capacity.py'], admitted.FROZEN_SHA)
        for relative in ('fixed-plan.json', 'staged-plan.json', 'client-stage.json', admitted.ADMISSION_RECORD,
                         'generator/' + study.LIBRARY, 'generator/' + study.SIDECAR,
                         'generator/provenance/admitted64.py', 'generator/provenance/count-limit-64.md',
                         'generator/sharded/source/phase_engine.c'):
            path = root / relative
            data = path.read_bytes()
            with self.subTest(relative=relative):
                path.unlink()
                with self.assertRaises(FileNotFoundError):
                    replay()
                path.write_bytes(data + b' ')
                with self.assertRaises(ValueError):
                    replay()
                path.write_bytes(data)

        original_read = Path.read_bytes
        for relative in study.LIVE_PINS:
            path = study.REPO / relative
            for missing in (False, True):
                def read_bytes(p):
                    if p == path and missing:
                        raise FileNotFoundError(p)
                    data = original_read(p)
                    return data + b' ' if p == path else data

                error = FileNotFoundError if missing else ValueError
                with (self.subTest(relative=relative, missing=missing),
                      patch.object(Path, 'read_bytes', read_bytes),
                      patch.object(study, 'endpoints', side_effect=AssertionError('unverified plan')),
                      self.assertRaisesRegex(error, relative)):
                    replay()

        old_build = {**stage['build'], 'library_build': self.deep}
        old_stage = study.stage_fields(self.hosts['client'], self.files, old_build,
                                       study.digest(study.canonical(old_build)), self.vanilla)
        self.write(sidecar, old_build)
        self.write(root / 'client-stage.json', old_stage)
        with self.assertRaisesRegex(ValueError, 'build receipt mismatch'):
            replay()
        with patch.object(admitted, 'FROZEN_SHA', '0' * 64), self.assertRaisesRegex(ValueError, 'pinned'):
            admitted.load_profile()
        with patch.object(admitted, 'METHOD', self.root / 'missing.md'), self.assertRaises(FileNotFoundError):
            study.generator()

    def test_matching_digest_does_not_admit_invalid_elf(self):
        root = self.root / 'campaign'
        study.campaign_inputs(root, self.files, initialize=True)
        receipt = json.dumps(self.expected, sort_keys=True).encode() + b'\0'
        valid_elf = linux_elf_fixture(receipt)
        admitted.check_linux_library(linux_elf_fixture(receipt, gnu_hash=False), self.expected)
        for label, data in (
                ('pseudo library', b'\x7fELF\0' + receipt),
                ('not a shared object', valid_elf[:16] + b'\x02' + valid_elf[17:]),
                ('missing export', valid_elf.replace(b'wr_run_shard\0', b'xx_run_shard\0')),
                ('unresolvable export', valid_elf.replace(struct.pack('<I', 0xcff43fd2), b'\0' * 4))):
            with self.subTest(label=label):
                stage, built = self.stage_fixture(data)
                with self.assertRaisesRegex(ValueError, 'archived Linux library'):
                    admitted.archive_staged_build(root, self.files, stage, built)
                self.assertFalse((root / admitted.ADMISSION_RECORD).exists())
                self.write(root / 'client-stage.json', stage)
                self.write(root / 'generator' / study.SIDECAR, stage['build'])
                self.write(root / admitted.ADMISSION_RECORD, built['admission'])
                self.write(root / 'staged-plan.json', admitted.staged_plan(self.files, stage))
                (root / 'generator' / study.LIBRARY).write_bytes(data)
                with (patch.object(study, 'endpoints', side_effect=AssertionError('unverified ELF')),
                      self.assertRaisesRegex(ValueError, 'archived Linux library')):
                    study.replay(root, self.files, self.expected)
                (root / admitted.ADMISSION_RECORD).unlink()
                self.assertFalse((root / 'replay').exists())

    def test_externally_observed_stage_rejects_a_self_consistent_substitute(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            path=root/'staged-plan.json'
            path.write_bytes(b'authentic controller capture')
            observed=study.base.sha(path)
            admitted.require_observed_stage(root,observed)
            # A self-consistent alternate library/probe bundle changes its compiled plan.
            stage,_=self.stage_fixture()
            path.write_bytes(study.canonical(admitted.staged_plan(self.files,stage)))
            with self.assertRaises(ValueError):
                admitted.require_observed_stage(root,observed)
            with self.assertRaises(ValueError):
                admitted.require_observed_stage(root,None)

    def test_stage_wires_full_probe_and_provenance_before_publish(self):
        root = self.root / 'campaign'
        study.campaign_inputs(root, self.files, initialize=True)
        stage, built = self.stage_fixture()
        client = self.hosts['client']
        actions = []
        uploads = {}

        def get(host, cmd, **kwargs):
            self.assertEqual(host, client)
            entry, action, prefix, boot, cutoff, files, expected, commands = cmd[cmd.index('-c') + 1:]
            compile(entry, 'remote stage fixture', 'exec')
            self.assertIn('admission = admission_probe(path, json.loads(commands), tmp)', entry)
            self.assertIn("admission=dict(library_sha256=proof['library'], report=admission)", entry)
            self.assertEqual((prefix, boot, cutoff), (stage['prefix'], client['boot'], study.base.LAUNCH_AT))
            self.assertEqual(json.loads(files), stage['recipe']['input_sha256'])
            self.assertEqual(json.loads(expected), self.expected)
            self.assertEqual(json.loads(commands), admitted.probe_commands(self.hosts))
            actions.append(action)
            if action == 'prepare':
                return ''
            self.assertEqual(uploads, json.loads(files))
            self.assertFalse((root / 'client-stage.json').exists())
            return json.dumps(dict(built, build=stage['build'], sidecar_sha256=stage['build_sidecar_sha256']))

        def upload(host, src, dst, sha):
            self.assertEqual(host, client)
            self.assertEqual(study.base.sha(src), sha)
            uploads[dst.removeprefix(stage['prefix'] + '/')] = sha

        def live_helpers(hosts):
            self.assertEqual(actions, ['preflight'])
            self.assertEqual(hosts, self.hosts)
            return None, None, SimpleNamespace(get=get, upload=upload)

        with (patch.object(study.time, 'time', return_value=STARTED),
              patch.object(study, 'preflight', side_effect=lambda *args: actions.append('preflight')),
              patch.object(study, 'live_helpers', side_effect=live_helpers),
              patch.object(study, 'idle'), patch.object(study, 'check_deployment')):
            record = study.stage(root, self.hosts, self.identity, self.vanilla, self.files, self.expected)
        self.assertEqual(actions, ['preflight', 'prepare', 'build'])
        self.assertEqual(record, study.load_stage(root, client, self.files, self.expected, self.vanilla))
        self.assertEqual(uploads['provenance/admitted64.py'], study.base.sha(admitted.WRAPPER))
        self.assertEqual(uploads['provenance/count-limit-64.md'], admitted.METHOD_SHA)

    def raw_fixture(self, case, stage):
        trial = self.intent(case, 1, stage)
        folder = self.root / case.ident
        capture = folder / ('capture-' + 'b' * 32)
        raw = capture / 'client/raw'
        self.write(folder / 'client-stage.json', stage)
        self.write(capture / 'trial.json', {**trial, 'client_exit': 0, 'server_exit': 0})
        cfg = dict(size=64, host='10.10.1.1', port=case.port, rate=8, registered=256, active=64,
                   warmup=16, count=40, shards=8, cpus=list(range(2, 10)), drain_seconds=4,
                   drain_ns=4 * NS, max_outstanding_bytes_per_connection=16 << 20,
                   library=stage['prefix'] + '/' + study.LIBRARY, bench_dir=stage['prefix'] + '/bench',
                   output=trial['remote']['client'] + '/raw')
        hashes = {name + '_sha256': stage[key] for name, key in (
            ('library', 'library'), ('producer', 'client.py'),
            ('fast_client', 'fast_client.py'), ('echo_client', 'echo_client.py'))}
        placements = [dict(cpu=k + 2, affinity=[k + 2]) for k in range(8)]
        meta = dict(config=cfg, hashes={**hashes, 'library_build': self.expected},
                    generator='sharded-spin-poll', complete=True, control_complete=True, errors=[],
                    environment=dict(platform='linux', socketpair_fixture=False), phases=[],
                    workers=[dict(startup_placement=cpu) for cpu in placements])
        raw.mkdir(parents=True)
        for name, epoch, count in [('warmup', NS, 16), ('measure', 4 * NS, 40)]:
            shards = []
            for k, cpu in enumerate(placements):
                offsets = [i * NS // 8 for i in range(k, count, 8)]
                data = b''.join(struct.pack('<QQQII', epoch + t, epoch + t, epoch + t + 1, 64, 1)
                                for t in offsets)
                filename = f'{name}-shard-{k}.bin'
                (raw / filename).write_bytes(data)
                shards.append(dict(file=filename, shard_id=k, sha256=study.digest(data), result=0,
                                   malformed_ok_rows=0, placement_before=cpu, placement_after=cpu,
                                   engine_stats=dict(start_ns=epoch, elapsed_ns=offsets[-1] + 1,
                                                     high_water=1, error_status=0)))
            meta['phases'].append(dict(name=name, epoch_ns=epoch, count=count, shards=shards,
                                       deadline_ns=epoch + (count - 1) * NS // 8 + 4 * NS))
        server = capture / 'server/server'
        self.write(server / 'host.json', dict(complete=True, errors=[], runtime_cpu_ns=1, iokernel_cpu_ns=2))
        (server / 'server.log').write_text(
            f'directpath enabled\nselected queue steering mode\n0000:41:00.0\nLISTENING {case.port}\n'
            + json.dumps(dict(mode='direct', warmup_completed=16, measured_completed=40, errors=0,
                              cpu_start_ns=0, cpu_end_ns=1), separators=(',', ':')) + '\n')
        return capture, meta

    def test_64_byte_raw_reader_rejects_false_attestation_and_rows(self):
        stage, _ = self.stage_fixture()
        with patch.object(study, 'RATES', (8, 16, 24)):
            capture, meta = self.raw_fixture(study.Case('direct', 64, 8, 1), stage)
        path = capture / 'client/raw/metadata.json'
        self.write(path, meta)
        read = study.private_auditors()['read']
        self.assertTrue(read(capture)['valid'])
        for high_water in (0, 2, 5000):
            altered = copy.deepcopy(meta)
            altered['phases'][1]['shards'][0]['engine_stats']['high_water'] = high_water
            self.write(path, altered)
            with self.assertRaisesRegex(ValueError, 'ring depth'):
                read(capture)
        for key, value in [('size', 4096), ('max_outstanding_bytes_per_connection', 1 << 20)]:
            altered = copy.deepcopy(meta)
            altered['config'][key] = value
            self.write(path, altered)
            with self.assertRaises((ValueError, AssertionError)):
                read(capture)
        altered = copy.deepcopy(meta)
        altered['hashes']['library_build'] = self.deep
        self.write(path, altered)
        with self.assertRaisesRegex(ValueError, 'raw build receipt mismatch'):
            read(capture)
        shard = meta['phases'][1]['shards'][0]
        rows = path.parent / shard['file']
        data = bytearray(rows.read_bytes())
        struct.pack_into('<I', data, 24, 4096)
        rows.write_bytes(data)
        shard['sha256'] = study.digest(data)
        self.write(path, meta)
        with self.assertRaises(AssertionError):
            read(capture)

    def test_strict_upper_requires_all_adverse_and_matching_controls(self):
        rows = []
        for case in study.schedule():
            status = 'sustained' if case.mode == 'linux' or case.rate == 560000 else 'measured_adverse'
            if case.mode == 'native' and case.rate == 640000:
                status = 'measured_ring_overflow'
            if (case.mode, case.rate, case.rep) == ('linux', 900000, 3):
                status = 'network_evidence'
            rows.append(dict(mode=case.mode, rate=case.rate, rep=case.rep, status=status))
        arms = study.endpoints(rows)
        self.assertEqual((arms['direct']['lower'], arms['direct']['upper']), (560000, 640000))
        self.assertEqual((arms['native']['lower'], arms['native']['upper']), (560000, None))
        for row in rows:
            if row['status'] == 'network_evidence':
                row['status'] = 'sustained'
        self.assertEqual(study.endpoints(rows)['native']['upper'], 720000)


if __name__ == '__main__':
    unittest.main(verbosity=2)

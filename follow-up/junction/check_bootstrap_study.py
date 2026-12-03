#!/usr/bin/env python3
"""Offline fixtures for the isolated bootstrap collector, with no host transport."""
import ast
from contextlib import redirect_stderr, redirect_stdout
import copy
import csv
import io
import json
import os
from pathlib import Path
import random
import re
import sys
import tarfile
import tempfile
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.dont_write_bytecode = True
import bootstrap_study as study
from check_tenant_actor import GOOD_LOG, Clock, process
from check_tenant_study import unloaded


PILOT, HELD = (study.STAMPS[name] for name in ('pilot', 'held'))
STOCK2_LOG = GOOD_LOG.replace(b'CPU 04', b'CPU 02', 3).replace(
    b'[  0.155963]', b'[  0.000104] CPU 02| <5> init: spawning 1 kthreads\n[  0.155963]')
SCHED_SHA = {'hw50': 'a' * 64, 'shared': 'b' * 64}
ELF_SHA = 'd' * 64
APP_ROOT = study.REPLAY.REMOTE
SVC = study.REPLAY.SRV
BOOT = study.BOOTS[0]
WIN = [100_000_000, 24_100_000_000]
OVERLAP = [7_000_000_000, 14_800_000_000]


def actor_model():
    module = ModuleType('generated_bootstrap_actor')
    exec(compile(study.actor_source(), study.ACTOR_NAME, 'exec'), module.__dict__)
    return module


def json_bytes(value):
    return (json.dumps(value, sort_keys=True) + '\n').encode()


def put_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(json_bytes(value))


def archive(path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, 'w:gz') as stream:
        for name, payload in entries.items():
            info = tarfile.TarInfo('./' + name)
            info.size = len(payload)
            stream.addfile(info, io.BytesIO(payload))


def scheduler(mode):
    base = APP_ROOT + '/baseline/lib/caladan/iokerneld'
    executable = base if mode == 'hw50' else f'{SVC}/shared-control/{SCHED_SHA[mode]}/iokerneld'
    return dict(boot=BOOT, pid=300, start_ticks=400, sha256=SCHED_SHA[mode],
                argv=[executable, *actor_model().IAS_ARGS])


class FrozenDesign(unittest.TestCase):
    def test_order_and_contrasts(self):
        expected = (
            'ded stock4-alone stock4-pulse stock2-alone stock2-pulse shared4-alone shared4-pulse',
            'stock2-pulse stock2-alone shared4-pulse shared4-alone stock4-pulse stock4-alone ded',
            'ded shared4-alone shared4-pulse stock4-alone stock4-pulse stock2-alone stock2-pulse',
            'stock2-pulse stock2-alone shared4-pulse shared4-alone ded',
            'ded shared4-alone shared4-pulse stock2-alone stock2-pulse',
        )
        for stage, stamp, count in (('pilot', PILOT, 7), ('held', HELD, 31)):
            rows = study.order(stage, stamp)
            self.assertEqual(len(rows), count)
            by_case = {row['case']: row for row in rows}
            self.assertEqual(len(by_case), count)
            blocks = []
            for block, seed in enumerate(study.SEEDS[stage], 1):
                members = [row for row in rows if row['block'] == block]
                suffixes = [row['case'].removeprefix(f'{stamp}-b{block}-') for row in members]
                self.assertEqual(suffixes, expected[block-1].split())
                self.assertTrue(all(row['seed'] == seed for row in members))
                arms = {row['arm'] for row in members if row['role'] == 'pulse'}
                blocks.append(arms)
            for row in rows:
                self.assertEqual(by_case[row['ded']]['mode'], 'hw50')
                if row['role'] == 'dedicated':
                    self.assertIsNone(row['arm'])
                    continue
                alone = by_case[row['alone']]
                self.assertEqual((alone['arm'], alone['epoch'], alone['seed']),
                                 (row['arm'], row['epoch'], row['seed']))
                self.assertEqual(row['mode'], study.ARMS[row['arm']][0])
            if stage == 'held':
                self.assertEqual(sum({'stock2', 'shared4'} <= arms for arms in blocks), 5)
                self.assertEqual(sum({'stock2', 'stock4'} <= arms for arms in blocks), 3)

    def test_real_schedule_generator_with_no_deployment_import(self):
        path = study.PARENT.FOLLOWUP / 'burst/capacity_trial.py'
        tree = ast.parse(path.read_bytes())
        generator, = (node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'schedule')
        methods = dict(random=random, csv=csv)
        exec(compile(ast.Module(body=[generator], type_ignores=[]), str(path), 'exec'), methods)
        hashes = study.schedules_for(SimpleNamespace(T=SimpleNamespace(schedule=methods['schedule'])))
        self.assertEqual(set(hashes), {'80711', '80721', '80722', '80723', '80724', '80725'})
        self.assertEqual(len(set(hashes.values())), 6)

    def test_order_cli_has_no_dependencies(self):
        with patch.object(study, 'dependencies', side_effect=AssertionError('attempted live setup')):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(study.main(['order', 'held', HELD]), 0)
            self.assertEqual(json.loads(output.getvalue()), study.order('held', HELD))
            for args in (['order', 'held', 'jf-cha-primary'], ['held', PILOT, '--plan-sha256', '0'*64],
                         ['pilot', HELD, '--plan-sha256', 'bad']):
                with self.subTest(args=args), redirect_stderr(io.StringIO()):
                    self.assertEqual(study.main(args), 1)

    def test_original_evidence_and_anchors(self):
        original = study.pinned_source('tenant_actor.py')
        generated = study.actor_source()
        self.assertEqual(generated, study.actor_source())
        self.assertIn(b"owned('bootstrap-alternative', directory(base))", generated)
        self.assertIn(b"owned('churn', directory(base))", original)
        self.assertIn(b"app_cpus=[2, 4] if args.mode == 'shared' else [4]", generated)
        self.assertNotIn(b"app_cpus=[2, 4] if args.bootstrap_cpu", generated)
        self.assertEqual(study.PARENT.METHOD['transient_cpu'], 4)
        parent = study.PARENT.capture_cache.__globals__
        derived = study.collector().capture_cache.__globals__
        self.assertIsNot(derived, parent)
        self.assertIs(parent['verify_sources'], study.PARENT.verify_sources)
        self.assertIs(derived['verify_sources'], study.verify_sources)
        self.assertEqual(derived['collect_epoch'].__code__.co_code, parent['collect_epoch'].__code__.co_code)
        actors = actor_model()
        original_model = study.source_namespace(original, Path('tenant_actor.py'))
        for symbol in ('scheduler', 'worker_live', 'check_phase', 'drive', 'owned_child', 'clean_child'):
            self.assertEqual(getattr(actors, symbol).__code__.co_code, original_model[symbol].__code__.co_code)
        self.assertEqual(actors.IAS_ARGS, original_model['IAS_ARGS'])
        self.assertEqual(actors.CONFIG, original_model['CONFIG'])
        self.assertEqual(actors.BOOT, study.BOOTS[0])
        for source in ('bad', 'marker marker'):
            with self.assertRaisesRegex(ValueError, 'anchor drift'):
                study.replace_anchor(source, 'marker', 'replacement')

    def test_selector_accepts_only_planned_arms_roles_and_namespaces(self):
        actor = actor_model()
        for stage, stamp in (('pilot', PILOT), ('held', HELD + '-fixture')):
            for row in study.order(stage, stamp):
                if row['role'] == 'pulse':
                    for role in ('pulse', 'sentinel'):
                        args = actor.arguments([role, row['case'], row['mode'], '1', '2', 'f'*64])
                        self.assertEqual(args.bootstrap_cpu, study.ARMS[row['arm']][1])
        for action, case, mode in (
            ('pulse', f'{PILOT}-b1-stock2-pulse', 'shared'),
            ('quiet', f'{PILOT}-b1-stock2-pulse', 'hw50'),
            ('sentinel', f'{PILOT}-b1-stock4-alone', 'hw50'),
            ('pulse', f'{PILOT}-b2-stock2-pulse', 'hw50'),
            ('pulse', f'{HELD}-b4-stock4-pulse', 'hw50'),
            ('pulse', 'jf-cha-other-b1-stock2-pulse', 'hw50'),
            ('pulse', f'{HELD}-b1-other-pulse', 'hw50'),
        ):
            with self.subTest(case=case, action=action, mode=mode), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    actor.arguments([action, case, mode, '1', '2', 'f'*64])


class DerivedActor(unittest.TestCase):
    def test_log_and_sample_failures(self):
        actor = actor_model()
        slot = {'child': {}}
        actor.evaluate_log(STOCK2_LOG, slot, {'app_cpus': [4]}, 2)
        self.assertEqual(slot['child']['bootstrap_cpu'], 2)
        self.assertEqual(len(slot['registration']), 5)
        lines = STOCK2_LOG.splitlines(keepends=True)
        bad = {f'early_{idx}': b''.join(lines[:idx] + [lines[idx].replace(b'CPU 02', b'CPU 04')] + lines[idx+1:])
               for idx in range(4)}
        bad.update(control=STOCK2_LOG.replace(b'CPU 04', b'CPU 02'), duplicate=STOCK2_LOG + lines[0],
                   after=b''.join(lines[:3] + [lines[4], lines[3], lines[5]]),
                   truncated=STOCK2_LOG[:-1], multiple_versions=STOCK2_LOG + lines[-1],
                   fake_prefix=STOCK2_LOG.replace(b'] CPU 02', b'] fake CPU 02', 1))
        for name, planted in bad.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                actor.evaluate_log(planted, {'child': {}}, {'app_cpus': [4]}, 2)
        for allowed in ([4], [2, 4]):
            actor.evaluate_log(GOOD_LOG, {'child': {}}, {'app_cpus': allowed}, 4)
            with self.assertRaisesRegex(ValueError, 'pre-registration'):
                actor.evaluate_log(GOOD_LOG.replace(b'CPU 04', b'CPU 02', 1),
                                   {'child': {}}, {'app_cpus': allowed}, 4)
        actor.stock2_sample(dict(cpu=2, cpus=[4]), dict(cpu=2, cpus=[2]))
        actor.stock2_sample(dict(cpu=4, cpus=[4]), dict(cpu=2, cpus=[4]))
        actor.stock2_sample(dict(cpu=4, cpus=[2]), dict(cpu=2, cpus=[2]))
        actor.stock2_sample(dict(cpu=4, cpus=[4]), dict(cpu=4, cpus=[2]))
        # The real runtime indents the address line inside the network-config block.
        actor.evaluate_log(STOCK2_LOG.replace(b'<5> addr:', b'<5>   addr:'), {'child': {}}, {'app_cpus': [4]}, 2)
        for sample, prior in ((dict(cpu=2, cpus=[2]), dict(cpu=4, cpus=[4])),
                              (dict(cpu=2, cpus=[2]), dict(cpu=2, cpus=[4])),
                              (dict(cpu=4, cpus=[2, 4]), None),
                              (dict(cpu=0, cpus=[2]), None)):
            with self.subTest(sample=sample, prior=prior), self.assertRaises(ValueError):
                actor.stock2_sample(sample, prior)

    def test_launch_checks_real_exec_path_slots_and_command(self):
        for arm, mode, cpu, log, delay, image, observations, error in (
            ('stock2', 'hw50', 2, STOCK2_LOG, 0, 'runtime', (2, 4), None),
            ('stock4', 'hw50', 4, GOOD_LOG, 0, 'runtime', (4, 4), None),
            ('shared4', 'shared', 4, GOOD_LOG, 0, 'runtime', (4, 2), None),
            ('stock2', 'hw50', 2, STOCK2_LOG, .751, 'runtime', (2, 4), '750 ms'),
            ('stock2', 'hw50', 2, STOCK2_LOG, 0, 'taskset', (2, 4), 'identity was verified'),
            ('stock2', 'hw50', 2, STOCK2_LOG, 0, 'runtime', (4, 2), 'returned to CPU 2'),
            ('stock2', 'hw50', 2, STOCK2_LOG, 0, 'wrong', (2, 4), 'unexpected executable'),
        ):
            with self.subTest(arm=arm, delay=delay, image=image, observations=observations):
                self.launch_fixture(arm, mode, cpu, log, delay, image, observations, error)

    def launch_fixture(self, arm, mode, cpu, log, delay, image, observations, error):
        actor = actor_model()
        clock = Clock()
        unit = dict(cgroup='/fixture', lineage=[process(400, 1, 0)])
        info = dict(process(500, 400, cpu), cgroup=unit['cgroup'])
        binary = str(actor.ROOT / actor.RUNTIME)
        image_path = {'taskset': '/usr/bin/taskset', 'runtime': binary, 'wrong': '/different/elf'}[image]
        argv = ['taskset', '-c', str(cpu), *actor.runtime_args(
            Path('/fake/runtime.config'), SimpleNamespace(pw_uid=1000, pw_gid=1001), 47,
            [str(actor.ROOT / actor.MEMCACHED), '-V'])]
        args = actor.arguments(['pulse', f'{PILOT}-b1-{arm}-pulse', mode, '300', '400', 'a'*64])
        self.assertEqual(argv[2], str(args.bootstrap_cpu))
        executable = {'path': binary}
        receipt = dict(unit=unit, scheduler={'app_cpus': sorted(study.REPLAY.CPU[mode])},
                       argv=argv, env={'LANG': 'C'}, software={'files': {'runtime': executable}})
        slot = actor.slot_record(1)
        slot.update(intended_host_ns=clock.ns, deadline_host_ns=clock.ns + actor.GATE)
        started = clock.ns
        active = False
        sampled = 0

        def own(child, lease, expected=None):
            return dict(info, cpu=observations[min(sampled, 1)])

        def affinity(pid):
            return {observations[min(sampled, 1)]}

        def exe(proc, witness):
            self.assertEqual(proc.name, '500')
            self.assertEqual(witness, executable)

        def pause(seconds):
            nonlocal sampled
            sampled += 1
            clock.sleep(seconds)

        def spawn(command, **kwargs):
            nonlocal active, started
            self.assertEqual(command, argv)
            self.assertEqual(kwargs['cwd'], actor.ROOT)
            self.assertTrue(kwargs['start_new_session'])
            self.assertEqual(command[-3:], ['--', str(actor.ROOT / actor.MEMCACHED), '-V'])
            reader, writer = os.pipe()
            os.write(writer, log)
            os.close(writer)
            clock.sleep(delay)
            started = clock.ns
            active = True
            return SimpleNamespace(pid=500, stdout=os.fdopen(reader, 'rb'), wait=reap)

        def reap(timeout):
            nonlocal active
            self.assertEqual(timeout, 1)
            active = False
            return 0

        fake_os = SimpleNamespace(**vars(os))
        fake_os.readlink = lambda path: image_path
        fake_os.sched_getaffinity = affinity
        fake_os.killpg = Mock()
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.multiple(actor, os=fake_os, time=SimpleNamespace(monotonic_ns=clock.monotonic_ns, sleep=pause),
                           guard_time=Mock(), owned_child=own, verify_exe=Mock(side_effect=exe),
                           child_exited=lambda _: clock.ns >= started + 15_000_000,
                           unit_members=lambda _: {400, 500} if active else {400}),
            patch.object(actor.subprocess, 'Popen', side_effect=spawn) as popen,
        ):
            if error:
                with self.assertRaisesRegex(ValueError, error):
                    actor.launch(slot, receipt, Path(directory), lambda: None)
            else:
                actor.launch(slot, receipt, Path(directory), lambda: None)
                self.assertTrue(slot['child']['unit_clean'])
                self.assertEqual(slot['child']['exit_observation'], 'waitid')
                self.assertEqual(slot['log']['sha256'], study.sha(log))
                self.assertEqual(slot['child']['bootstrap_cpu'], cpu)
                self.assertGreater(actor.verify_exe.call_count, 0)
                if cpu == 2:
                    self.assertEqual([s['cpu'] for s in slot['child']['runtime_samples']], [2, 4, 4])
                else:
                    self.assertNotIn('runtime_samples', slot['child'])
            popen.assert_called_once()
            self.assertFalse(active)


class ClosedPilot(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        raw = Path(temporary.name).resolve()
        self.remote = SimpleNamespace(
            raw=raw, svcroot=SVC, clroot='/client/followup', BOOTS=study.BOOTS,
            LAUNCH_AT=study.LAUNCH, STOP_AT=study.STOP,
            server={'boot': BOOT, 'root': APP_ROOT}, client={'boot': study.BOOTS[1], 'root': '/client'},
            check_live=Mock(), get=Mock(side_effect=self.host_command), put=Mock(side_effect=self.upload),
        )
        inventory = dict(server=dict(processes=[], policies=[]), client=dict(processes=[], policies=[]))
        self.deps = SimpleNamespace(R=self.remote, C=SimpleNamespace(OUT=raw/'junction-focus'),
                                    B=SimpleNamespace(inventory=Mock(return_value=inventory)),
                                    T=SimpleNamespace(schedule=self.schedule))
        self.folder = study.directory_for(self.deps, HELD)
        self.io = {mode: {key: scheduler(mode)[key] for key in ('argv', 'sha256')} for mode in SCHED_SHA}
        self.server_pins = {study.REPLAY.RUNTIME: ELF_SHA, study.REPLAY.CACHE: ELF_SHA}
        self.server_pins.update({identity['argv'][0]: identity['sha256'] for identity in self.io.values()})
        self.uploads = {}
        self.pin_check = patch.multiple(
            study.PARENT, pins_for=Mock(return_value=(self.io, self.server_pins, {'/client/elf': ELF_SHA})),
            local_pins=Mock(return_value={'software.json': ELF_SHA}),
        )
        self.pin_check.start()
        self.addCleanup(self.pin_check.stop)
        self.staging = study.stage(self.deps, PILOT, HELD)
        self.deployment, self.plans, self.seal, self.seal_sha = study.load_frozen(self.deps, self.folder)
        self.pilot, self.pilot_sha = self.plans['pilot']
        self.held, self.held_sha = self.plans['held']
        self.run = self.folder / 'pilot'

    @staticmethod
    def schedule(path, rate, sec, index, total, phase, seed):
        path.write_bytes(json_bytes([rate, sec, index, total, phase, seed]))
        return rate * sec

    def host_command(self, host, argv, **kwargs):
        if argv[0] == 'mkdir':
            return ''
        if argv[0] == 'sha256sum':
            return self.uploads[argv[1]] + '  ' + argv[1]
        self.assertEqual(argv[:6], ['/usr/bin/taskset', '-c', '0', '/usr/bin/python3', '-c', study.PARENT.HOST_PROBE])
        boot, files, cpus = json.loads(argv[6])
        self.assertEqual(host['boot'], boot)
        pins = {name: self.uploads.get(name, self.server_pins.get(name, ELF_SHA)) for name in files}
        topology = {str(cpu): dict(physical_package_id='0', core_id=str(cpu),
                                   thread_siblings_list=f'{cpu},{cpu+16}') for cpu in cpus}
        return json.dumps(dict(boot=boot, kernel='fixture', machine='x86_64', online='0-31',
                               topology=topology, pins=pins))

    def upload(self, host, path, remote):
        self.assertEqual(host, self.remote.server)
        self.assertEqual(path, self.folder / study.ACTOR_NAME)
        self.assertEqual(path.read_bytes(), study.actor_source())
        self.uploads[remote] = study.PARENT.digest(path)

    def test_stage_source_hardware_and_prospective_seal(self):
        self.assertEqual(len(self.held['rows']), 31)
        self.assertEqual(self.seal_sha, self.staging['seal_sha256'])
        self.assertEqual(self.seal['pilot_plan_sha256'], study.PARENT.digest(self.folder/'pilot-plan.json'))
        self.assertEqual(self.seal['held_plan_sha256'], study.PARENT.digest(self.folder/'held-plan.json'))
        study.verify_stage(self.deps, self.folder, self.deployment)
        actor = self.deployment['actor']
        self.assertTrue(actor['path'].startswith(SVC + '/bootstrap-alternative-actors/' + HELD + '/'))
        self.assertEqual(self.uploads[actor['path']], actor['sha256'])
        self.assertEqual(self.deployment['hardware']['server']['pins'][actor['path']], actor['sha256'])
        for name in ('tenant_actor.py', 'tenant_study.py'):
            self.assertEqual(self.deployment['sources'][f'junction/{name}'], study.PINS[name])
        self.assertIn('junction/bootstrap_study.py', self.deployment['sources'])
        self.assertFalse((self.deps.C.OUT / 'tenant-churn').exists())
        self.assertFalse(self.run.exists())

    def test_failed_boot_claim_source_capture_and_plan(self):
        self.remote.client['boot'] = BOOT
        with self.assertRaisesRegex(ValueError, 'pair claims'):
            study.load_frozen(self.deps, self.folder)
        self.remote.client['boot'] = study.BOOTS[1]
        hardware = copy.deepcopy(self.deployment['hardware'])
        hardware['server']['boot'] = study.BOOTS[1]
        with self.assertRaisesRegex(ValueError, 'hardware boot'):
            study.check_host_claims(self.deps, hardware)
        capture = self.folder / study.ACTOR_NAME
        source = capture.read_bytes()
        capture.write_bytes(source + b'# drift\n')
        with self.assertRaisesRegex(ValueError, 'derived source'):
            study.load_frozen(self.deps, self.folder)
        capture.write_bytes(source)
        path = self.folder/'held-plan.json'
        original = path.read_bytes()
        changed = copy.deepcopy(self.held)
        changed['rows'][1]['seed'] = 80621
        put_json(path, changed)
        with self.assertRaisesRegex(ValueError, 'frozen design'):
            study.load_frozen(self.deps, self.folder)
        path.write_bytes(original + b' ')
        with self.assertRaisesRegex(ValueError, 'seal'):
            study.load_frozen(self.deps, self.folder)

    def test_wrong_hardware_and_server_actor_hash_fail(self):
        actor_path = self.deployment['actor']['path']
        self.uploads[actor_path] = '7' * 64
        with self.assertRaisesRegex(ValueError, 'deployed software or actor hash'):
            study.verify_stage(self.deps, self.folder, self.deployment)

    def test_systemd_argv_probe_and_scoped_inventory(self):
        row = next(r for r in self.pilot['rows'] if r['arm'] == 'stock2' and r['role'] == 'pulse')
        cell = self.folder/'command-fixture'
        cell.mkdir()
        actor = study.collector().ActorRun(self.deps, cell, row, 'sentinel', self.deployment['actor'], scheduler('hw50'))
        self.assertEqual(actor.unit, f"junction-churn-{row['case']}-sentinel.service")
        self.assertEqual(actor.path, f"{SVC}/bootstrap-alternative/{row['case']}/sentinel")
        expected = unloaded(actor.unit, exists=False) | dict(boot=BOOT, wall_ns=(study.LAUNCH-9)*10**9)
        with patch.object(self.remote, 'get', return_value=json.dumps(expected)) as probe:
            actor.prepare(before_host_ns=90)
        argv = probe.call_args.args[1]
        self.assertEqual(argv[-3:], [BOOT, actor.unit, actor.path])
        self.assertEqual(argv[2:7], ['/usr/bin/taskset', '-c', '0', '/usr/bin/python3', '-c'])
        compile(argv[7], '<unit-probe>', 'exec')
        self.assertIn('--property=KillMode=control-group', actor.command)
        self.assertIn('--property=RuntimeMaxSec=60s', actor.command)
        self.assertEqual(actor.command[10:15], ['/usr/bin/taskset', '-c', '0', '/usr/bin/python3',
                                                self.deployment['actor']['path']])
        other = study.collector().ActorRun(self.deps, cell, row, 'pulse', self.deployment['actor'], scheduler('hw50'))
        occupied = expected | dict(unit=other.unit, populated=True, events=['populated 1'])
        with patch.object(self.remote, 'get', return_value=json.dumps(occupied)):
            with self.assertRaisesRegex(ValueError, 'unit or output already exists'):
                other.prepare()
        scanner_path = study.PARENT.FOLLOWUP / 'burst/stack_period.py'
        scanner_tree = ast.parse(scanner_path.read_bytes())
        initial = next(ast.literal_eval(node.value) for node in scanner_tree.body
                       if isinstance(node, ast.Assign) and any(getattr(t, 'id', None) == 'SCAN' for t in node.targets))
        scanner = SimpleNamespace(SCAN=initial)
        self.remote.client['root'] = '/client'
        fake_imports = {'stack_period': scanner, 'remote_trial': self.remote}
        with patch.object(sys, 'path', sys.path.copy()), patch('importlib.import_module',
                 side_effect=lambda name: fake_imports.get(name, SimpleNamespace())):
            study.dependencies()
        compile(scanner.SCAN, '<churn-inventory>', 'exec')
        regex = re.search(r"re.fullmatch\(r'(junction-churn-jf-ch[^']+)'", scanner.SCAN)[1]
        self.assertRegex(actor.unit, regex)
        self.assertRegex('junction-churn-jf-cha-primary-b1-hw50-pulse-pulse.service', regex)
        self.assertIn('inventory boot changed', scanner.SCAN)
        self.assertIn('cgroup.events', scanner.SCAN)

    def make_pilot(self):
        for row in self.pilot['rows']:
            self.make_cell(row)
        self.bind_pilot()

    def make_cell(self, row):
        raw = self.deps.R.raw
        cell = self.run/'cells'/row['case']
        mode = row['mode']
        sched = scheduler(mode)
        captured = dict(counts_ok=True, client=dict(raw=dict(rows=96_000)), guest=dict(verified=dict(verified_bytes=65536)))
        put_json(cell/'intent.json', dict(started_ns=self.seal['sealed_ns']+10))
        paths = [cell]
        if row['epoch']:
            folder = raw/'capacity'/row['case']
            paths.append(folder)
            for name in ('trial.json', '0.tsv', '0.csv', 'digests.json', 'counts.json', 'group-result.json', 'analysis.json'):
                put_json(folder/name, {'fixture': name})
            service = raw/'services'/row['epoch']
            for name in ('host.tar.gz', 'verified-server.json', 'controller-end.json'):
                put_json(service/name, {'fixture': name})
            epoch = self.run/'epochs'/row['epoch']
            mapped = {}
            if mode == 'shared':
                mapping = 'shared-live-mapping-123.json'
                put_json(epoch/'phase-proof.json', {'mapping': mapping})
                put_json(self.deps.C.OUT/mapping, {'fixture': mode})
                mapped[str((self.deps.C.OUT/mapping).relative_to(raw))] = study.PARENT.digest(self.deps.C.OUT/mapping)
            put_json(epoch/'result.json', dict(files=study.PARENT.evidence_files(self.deps, service) | mapped))
        else:
            put_json(self.run/'epochs'/row['case']/'result.json', dict(files={}))
        if row['role'] != 'alone':
            guest = raw/'ias/guests'/row['case']
            paths.append(guest)
            argv = ['worker', '--uid=1000', '--gid=1001']
            env = dict(LANG='C')
            worker = dict(argv=argv, env=env, exit_host_ns=15_000_000_000)
            first = dict(host_ns=OVERLAP[0])
            first_line = json_bytes(first)
            archive(guest/'evidence.tar.gz', {'receipt.json': json_bytes(worker), 'samples.jsonl': first_line})
            put_json(guest/'command.json', argv)
            put_json(guest/'exit.json', dict(status=0))
            if row['role'] == 'pulse':
                put_json(cell/'scheduler.json', sched)
                captured.update(window_host_ns=WIN, overlap_host_ns=OVERLAP, acquisition_gate=False)
                self.make_roles(row, cell, sched, worker, first, first_line)
        put_json(cell/'result.json', dict(row=row, error=None, captured=captured,
                                         files=study.PARENT.evidence_files(self.deps, *paths)))

    def make_roles(self, row, cell, sched, worker, first, first_line):
        actor = actor_model()
        _, cpu = study.ARMS[row['arm']]
        source = dict(folder=f'{SVC}/ias/{row["case"]}', row=first, sha256=study.sha(first_line),
                      line=first_line.decode())
        predecessor = None
        for role, count in (('pulse', 6), ('sentinel', 1)):
            role_path = cell/role
            unit, argv = study.PARENT.actor_command(self.deployment['actor']['path'], row, role, sched)
            remote = f'{SVC}/bootstrap-alternative/{row["case"]}/{role}'
            cfg = Path(remote) / 'runtime.config'
            cgroup = '/system.slice/' + unit
            start = 6_000_000_000 if role == 'pulse' else WIN[1] + 1_000_000_000
            anchor = OVERLAP[0] if role == 'pulse' else start + 200_000_000
            end = 14_000_000_000 if role == 'pulse' else anchor + 600_000_000
            supervisor = process(300, 1, 0) | dict(cpus=[0], policy='SCHED_OTHER', argv=argv[13:])
            runtime_argv = ['taskset', '-c', str(cpu), *actor.runtime_args(cfg,
                SimpleNamespace(pw_uid=1000, pw_gid=1001), 47, [study.REPLAY.CACHE, '-V'])]
            programs = {key: dict(path=binary, sha256=self.server_pins[binary]) for key, binary in (
                ('runtime', study.REPLAY.RUNTIME), ('memcached', study.REPLAY.CACHE), ('scheduler', sched['argv'][0]))}
            lease = dict(name=unit, cgroup=cgroup, cpus=[0, 2, 3, 4])
            receipt = dict(schema_version=1, ok=True, error=None, signal=None, case=row['case'], action=role,
                           mode=row['mode'], boot=BOOT, supervisor=supervisor, unit=lease, armed_host_ns=start+1,
                           finished_host_ns=end-1, scheduler=sched | dict(
                               app_cpus=sorted(study.REPLAY.CPU[row['mode']]), executable=programs['scheduler']),
                           argv=runtime_argv, env=worker['env'], software=dict(files=programs),
                           config=dict(path=str(cfg), sha256=study.sha(study.REPLAY.TEMPLATE)), slots=[],
                           worker_input=source, preceding_actor=predecessor,
                           worker_receipt=None if role == 'pulse' else dict(
                               path=source['folder']+'/receipt.json', sha256=study.sha(json_bytes(worker))))
            entries = {'runtime.config': study.REPLAY.TEMPLATE}
            for index in range(1, count + 1):
                intended = anchor + (index * 10**9 if role == 'pulse' else 0)
                child_pid = 500 + index + 10 * (role == 'sentinel')
                child = dict(process(child_pid, supervisor['pid'], cpu), cgroup=cgroup)
                first_runtime = dict(child, cpus=[cpu], observed_host_ns=intended+3)
                last_runtime = dict(child, cpu=4, cpus=[4], observed_host_ns=intended+4)
                slot = actor.slot_record(index)
                slot.update(intended_host_ns=intended, deadline_host_ns=intended+750_000_000,
                            dispatch_host_ns=intended+1, start_host_ns=intended+2,
                            popen_return_host_ns=intended+3, exit_host_ns=intended+5,
                            cleanup_finished_host_ns=intended+6, finished_host_ns=intended+7,
                            ok=True, returncode=0, child=dict(pid=child_pid, at_spawn=child,
                               before_cleanup=child, first_runtime=first_runtime, last_runtime=last_runtime,
                               unit_clean=True, other_unit_pids=[], exit_observation='waitid'))
                log = STOCK2_LOG if cpu == 2 else GOOD_LOG
                actor.evaluate_log(log, slot, receipt['scheduler'], cpu)
                if cpu == 2:
                    slot['child']['runtime_samples'] = [first_runtime, last_runtime]
                name = f'slot-{index}.log'
                slot['log'] = dict(path=name, bytes=len(log), sha256=study.sha(log), complete=True)
                entries[name] = log
                receipt['slots'].append(slot)
            entries['actor.json'] = json_bytes(receipt)
            archive(role_path/'evidence.tar.gz', entries)
            put_json(role_path/'command.json', dict(unit=unit, argv=argv, ssh_argv=['fixture', *argv], remote=remote))
            for index, (step, host) in enumerate((('before', start), ('after', end), ('after-transfer', end+1))):
                item = unloaded(unit, exists=index > 0, host_ns=host)
                put_json(role_path/(step+'.json'), item | dict(boot=BOOT, wall_ns=(study.LAUNCH-90+index)*10**9))
            put_json(role_path/'result.json', dict(schema=1, drained=True, exit=0, issues=[],
                                                   archive_sha256=study.PARENT.digest(role_path/'evidence.tar.gz')))
            predecessor = dict(path=remote+'/actor.json', sha256=study.sha(entries['actor.json']))

    def bind_pilot(self):
        started = self.seal['sealed_ns'] + 1
        shared_bind = dict(study=study.STUDY, seal_sha256=self.seal_sha, held_plan_sha256=self.held_sha)
        manifest = dict(schema=1, **shared_bind, stage='pilot', complete=True, error=None,
                        plan_sha256=self.pilot_sha, deployment_sha256=self.pilot['deployment_sha256'],
                        started_ns=started, finished_ns=started+20, admission_sha256=None, outcomes=[],
                        files=study.PARENT.manifest_pins(self.deps, self.run))
        for row in self.pilot['rows']:
            result = self.run/'cells'/row['case']/'result.json'
            manifest['outcomes'].append(dict(case=row['case'], path=str(result.relative_to(self.deps.R.raw)),
                                             complete=True, sha256=study.PARENT.digest(result)))
        path = self.folder/'pilot-manifest.json'
        put_json(path, manifest)
        manifest_sha = study.PARENT.digest(path)
        replay = dict(schema=1, **shared_bind, method=study.ADMISSION_METHOD, stage='pilot', stamp=PILOT,
                      plan_sha256=self.pilot_sha, deployment_sha256=self.pilot['deployment_sha256'],
                      manifest_sha256=manifest_sha, reducer_sha256='a'*64, manifest_error=None,
                      integrity_errors=[], operational_gates_passed=True, passed=True, slo_gates_passed=False,
                      cells=[dict(row=row, operational_gate=True, gate=False) for row in self.pilot['rows']])
        report_path = self.folder/'pilot-replay.json'
        put_json(report_path, replay)
        token = dict(schema=1, **shared_bind, method=study.ADMISSION_METHOD, passed=True,
                     pilot_plan_sha256=self.pilot_sha, pilot_manifest_sha256=manifest_sha,
                     pilot_replay_sha256=study.PARENT.digest(report_path), admitted_ns=started+21)
        put_json(self.folder/'pilot-admission.json', token)

    def admission(self):
        return study.verify_admission(self.deps, self.folder, self.deployment, self.plans,
                                      self.seal, self.seal_sha, now_ns=time.time_ns())

    def test_operational_admission_ignores_slo(self):
        self.make_pilot()
        self.assertEqual(self.admission(), study.PARENT.digest(self.folder/'pilot-admission.json'))

    def test_admission_rejects_wrong_time_other_pilot_and_corruption(self):
        self.make_pilot()
        token_path = self.folder/'pilot-admission.json'
        token = json.loads(token_path.read_bytes())
        wrong = dict(schema=True, passed=1, held_plan_sha256='4'*64, pilot_plan_sha256='4'*64,
                     seal_sha256='4'*64, pilot_manifest_sha256='4'*64, pilot_replay_sha256='4'*64,
                     method='tenant-churn', admitted_ns=token['admitted_ns']-1)
        for key, value in wrong.items():
            with self.subTest(key=key):
                put_json(token_path, token | {key: value})
                with self.assertRaisesRegex(ValueError, 'independent pilot admission'):
                    self.admission()
        put_json(token_path, token)
        report_path = self.folder/'pilot-replay.json'
        report = json.loads(report_path.read_bytes())
        report['cells'][0]['operational_gate'] = False
        put_json(report_path, report)
        put_json(token_path, token | dict(pilot_replay_sha256=study.PARENT.digest(report_path)))
        with self.assertRaisesRegex(ValueError, 'replay did not pass'):
            self.admission()

    def test_rehashed_wrong_cpu_and_timing_still_reject_raw_actor(self):
        self.make_pilot()
        row = next(r for r in self.pilot['rows'] if r['arm'] == 'stock2' and r['role'] == 'pulse')
        cell = self.run/'cells'/row['case']
        role = cell/'pulse'
        target = role/'evidence.tar.gz'
        raw = study.REPLAY.archive(target)
        failures = {
            'wrong CPU': 'marker CPU', 'late slot': 'slot chronology',
            'bad actor ELF': 'different executable', 'missing runtime': 'complete live runtime',
            'reverse sample': 'returned to CPU 2',
        }
        for corruption, reason in failures.items():
            with self.subTest(corruption=corruption):
                entries = raw.copy()
                receipt = study.REPLAY.decode(entries['actor.json'])
                slot = receipt['slots'][0]
                if corruption == 'wrong CPU':
                    entries['slot-1.log'] = STOCK2_LOG.replace(b'CPU 02', b'CPU 00', 1)
                    slot['log']['sha256'] = study.sha(entries['slot-1.log'])
                elif corruption == 'late slot':
                    slot['exit_host_ns'] = slot['deadline_host_ns'] + 1
                elif corruption == 'bad actor ELF':
                    receipt['software']['files']['runtime']['sha256'] = '0'*64
                elif corruption == 'missing runtime':
                    slot['child']['runtime_samples'] = []
                else:
                    samples = slot['child']['runtime_samples']
                    samples.append(dict(samples[0], observed_host_ns=samples[-1]['observed_host_ns']))
                    slot['child']['last_runtime'] = samples[-1]
                entries['actor.json'] = json_bytes(receipt)
                archive(target, entries)
                role_result = role/'result.json'
                result = json.loads(role_result.read_bytes())
                put_json(role_result, result | dict(archive_sha256=study.PARENT.digest(target)))
                cell_result = cell/'result.json'
                result = json.loads(cell_result.read_bytes())
                for path in (target, role_result):
                    result['files'][str(path.relative_to(self.deps.R.raw))] = study.PARENT.digest(path)
                put_json(cell_result, result)
                self.bind_pilot()
                with self.assertRaisesRegex(ValueError, reason):
                    self.admission()

    def test_hardened_scope_rejects_primary_path_before_reading(self):
        self.make_pilot()
        path = self.run/'cells'/self.pilot['rows'][0]['case']/'result.json'
        receipt = json.loads(path.read_bytes())
        receipt['files']['junction-focus/tenant-churn/forbidden-held/result.json'] = '8'*64
        put_json(path, receipt)
        self.bind_pilot()
        with self.assertRaisesRegex(ValueError, 'out-of-scope'):
            self.admission()

    def test_held_requires_prior_admission_before_pair_contact_then_uses_all_rows(self):
        prior = self.remote.check_live.call_count
        with self.assertRaisesRegex(ValueError, 'invalid receipt path'):
            study.acquire(self.deps, 'held', HELD, self.held_sha)
        self.assertEqual(self.remote.check_live.call_count, prior)
        self.make_pilot()
        batches = []

        def collect(deps, run, plan, pin, deployment, rows, outcomes):
            self.assertEqual(plan, self.held)
            self.assertEqual(pin, self.held_sha)
            self.assertEqual(run, self.folder/'held')
            batches.append(rows)
            outcomes.extend(dict(case=row['case'], complete=True) for row in rows)

        driver = study.collector()
        driver.collect_epoch = collect
        with patch.object(study, 'collector', return_value=driver), redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(study.acquire(self.deps, 'held', HELD, self.held_sha), 0)
        self.assertEqual([row for batch in batches for row in batch], self.held['rows'])
        self.assertEqual(len(batches), 18)
        result = json.loads(stdout.getvalue())
        self.assertEqual(result['acquired'], 31)
        manifest = json.loads((self.folder/'held-manifest.json').read_bytes())
        self.assertEqual(manifest['admission_sha256'], study.PARENT.digest(self.folder/'pilot-admission.json'))
        with self.assertRaisesRegex(ValueError, 'already attempted'):
            study.acquire(self.deps, 'held', HELD, self.held_sha)


if __name__ == '__main__':
    unittest.main()

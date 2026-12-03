#!/usr/bin/env python3
"""Synthetic evidence checks for the offline bootstrap adjudicator."""
from copy import deepcopy
import io
import json
from pathlib import Path
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
import bootstrap_replay as replay

parent = replay.parent
STAMPS = {'pilot': 'jf-chp-synthetic', 'held': 'jf-cha-synthetic'}
DIGEST = 'a' * 64


def encode(record):
    return json.dumps(record).encode()


def rows_for(stage):
    stamp = STAMPS[stage]
    orders = [
        ('stock4', 'stock2', 'shared4'), ('stock2', 'shared4', 'stock4'),
        ('shared4', 'stock4', 'stock2'), ('stock2', 'shared4'), ('shared4', 'stock2'),
    ]
    rows = []
    for block, seed in enumerate(replay.SEEDS[stage], 1):
        den = replay.expected_row(stamp, block, seed, 'stock4', 'dedicated')
        arms = orders[block - 1]
        roles = ('alone', 'pulse') if block % 2 else ('pulse', 'alone')
        cells = [replay.expected_row(stamp, block, seed, arm, role) for arm in arms for role in roles]
        rows.extend([den, *cells] if block % 2 else [*cells, den])
    return rows


def write_plans(directory, **deployment):
    deployment_path = directory / 'deployment.json'
    deployment_path.write_bytes(encode(dict(stamps=STAMPS, created_ns=1, **deployment)))
    schedules = {str(seed): replay.hash_bytes(str(seed).encode())
                 for seeds in replay.SEEDS.values() for seed in seeds}
    hashes = {}
    for stage in replay.SEEDS:
        path = directory / f'{stage}-plan.json'
        plan = dict(schema=1, study=replay.STUDY, stage=stage, stamp=STAMPS[stage],
                    deployment_sha256=replay.hash_file(deployment_path), created_ns=1,
                    method=replay.METHOD, schedules=schedules, rows=rows_for(stage))
        path.write_bytes(encode(plan))
        hashes[stage] = replay.hash_file(path)
    (directory/'stage-seal.json').write_bytes(encode(dict(schema=1,study=replay.STUDY,
        deployment_sha256=replay.hash_file(deployment_path),sealed_ns=2,pilot_plan_sha256=hashes['pilot'],
        held_plan_sha256=hashes['held'])))
    return hashes


class PlanTests(unittest.TestCase):
    def test_frozen_design_and_alternative_balanced_orders(self):
        replay.validate_rows('pilot', STAMPS['pilot'], rows_for('pilot'))
        held = rows_for('held')
        replay.validate_rows('held', STAMPS['held'], held)
        held[1:7] = held[3:7] + held[1:3]
        held[7:13] = held[9:13] + held[7:9]
        held[15:21] = held[17:21] + held[15:17]
        replay.validate_rows('held', STAMPS['held'], held)

    def test_corrupt_matches_and_counterbalance(self):
        held = rows_for('held')
        for field, value in (('seed', 80724), ('epoch', 'other'), ('role', 'quiet'),
                             ('mode', 'shared'), ('alone', 'foreign-alone'), ('arm', 'stock2'),
                             ('ded', 'wrong-dedicated'), ('block', True)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                rows = deepcopy(held)
                rows[1][field] = value
                replay.validate_rows('held', STAMPS['held'], rows)
        for rows in (held[:-1], held[:1] + held[3:5] + held[1:3] + held[5:],
                     held[:1] + held[2:3] + held[1:2] + held[3:],
                     held[:26] + held[28:30] + held[26:28] + held[30:]):
            with self.assertRaises(ValueError):
                replay.validate_rows('held', STAMPS['held'], rows)


def runtime_log(bootstrap):
    markers = {
        'provisioned': f'CPU {bootstrap:02d}| <5> cfg: provisioned 1 cores (0 guaranteed, 1 burstable, 0 spinning)',
        'priority': f'CPU {bootstrap:02d}| <5> cfg: task is best effort (BE)',
        'address': f'CPU {bootstrap:02d}| <5> addr: 10.10.1.4',
        'control': 'CPU 04| <5> started control server on port 47',
    }
    early = list(markers.values())[:-1]
    if bootstrap == 2:
        early.append('CPU 02| <5> thread: spawning 1 kthreads')
    return markers, ('\n'.join([*early, markers['control'], 'memcached 1.6.24']) + '\n').encode()


def event(index, anchor, boot_cpu, group):
    intended = anchor + index * replay.PULSE_NS
    pid = 500 + index
    process = dict(pid=pid, pgrp=pid, session=pid, start_ticks=pid * 5, ppid=301,
                   cgroup=group, state='S')
    observations = [dict(process, cpu=cpu, cpus=[cpu], observed_host_ns=intended + 20 + i)
                    for i, cpu in enumerate([boot_cpu, 4])]
    registration, log = runtime_log(boot_cpu)
    slot = dict(number=index, ok=True, error=None, timed_out=False, intended_host_ns=intended,
                deadline_host_ns=intended + replay.LIMIT_NS, dispatch_host_ns=intended + 1,
                start_host_ns=intended + 2, popen_return_host_ns=intended + 3,
                exit_host_ns=intended + 30, cleanup_finished_host_ns=intended + 40,
                finished_host_ns=intended + 50, returncode=0, version_line=replay.VERSION.decode(),
                child=dict(pid=pid, at_spawn=process, before_cleanup=process, bootstrap_cpu=boot_cpu,
                           unit_clean=True, other_unit_pids=[], exit_observation='waitid',
                           first_runtime=observations[0], last_runtime=observations[-1],
                           runtime_samples=observations),
                registration=registration,
                log=dict(path=f'slot-{index}.log', bytes=len(log), sha256=replay.hash_bytes(log), complete=True))
    return slot, log


class ActorTests(unittest.TestCase):
    def test_stock2_samples_and_registration_fail_closed(self):
        anchor = replay.PULSE_NS
        receipt = dict(case='synthetic-stock2', mode='hw50', unit=dict(cgroup='/test'),
                       supervisor=dict(pid=301))
        limits = (anchor, anchor + 2 * replay.PULSE_NS)
        slot, log = event(1, anchor, 2, '/test')

        def reduce(raw=slot, text=log):
            data = deepcopy(raw)
            data['log'].update(bytes=len(text), sha256=replay.hash_bytes(text))
            return replay.stock2_slot(data, 1, 'pulse', anchor, receipt, {'slot-1.log': text}, limits)

        self.assertEqual(reduce()['sampled_runtime_cpus'], [2, 4])
        self.assertEqual(reduce()['control_log_cpu'], 4)
        for text in (log.replace(b'CPU 02', b'CPU 03', 1),
                     log.replace(b'CPU 04', b'CPU 02'), log.replace(b'spawning 1', b'spawning 2'),
                     log + b'memcached 1.6.24\n', log[:-1],
                     b'\n'.join(log.splitlines()[:3] + [log.splitlines()[4], log.splitlines()[3]]
                                + log.splitlines()[5:]) + b'\n'):
            with self.assertRaises(ValueError):
                reduce(text=text)
        for field, value in (('returncode', 1), ('finished_host_ns', slot['deadline_host_ns'] + 1),
                             ('timed_out', True)):
            with self.assertRaises(ValueError):
                reduce(slot | {field: value})
        bad = deepcopy(slot)
        child = bad['child']
        last = dict(child['last_runtime'], cpu=2, cpus=[2],
                    observed_host_ns=child['last_runtime']['observed_host_ns'] + 1)
        # Both endpoints are CPU2. The intermediate CPU4 still makes this invalid.
        child['last_runtime'] = last
        child['runtime_samples'].append(last)
        with self.assertRaisesRegex(ValueError, 'reversion'):
            reduce(bad)
        bad = deepcopy(slot)
        bad['child']['runtime_samples'][0]['cpus'] = [2, 4]
        with self.assertRaisesRegex(ValueError, 'CPU'):
            reduce(bad)
        bad = deepcopy(slot)
        del bad['child']['runtime_samples']
        with self.assertRaises(KeyError):
            reduce(bad)
        with self.assertRaises(KeyError):
            replay.stock2_slot(slot, 1, 'pulse', anchor, receipt, {}, limits)

    def test_actor_archive_custody_and_ordinary_arms(self):
        for arm in replay.ARMS:
            with self.subTest(arm=arm), TemporaryDirectory() as work:
                raw = Path(work).resolve()
                with patch.object(parent, 'RAW', raw):
                    self.check_actor_archive(raw, arm)

    def check_actor_archive(self, raw, arm):
        mode, boot_cpu = replay.ARMS[arm]
        row = replay.expected_row(STAMPS['pilot'], 1, 80711, arm, 'pulse')
        case = row['case']
        folder = raw / 'pulse'
        folder.mkdir()
        unit = f'junction-churn-{case}-pulse.service'
        group = '/system.slice/' + unit
        remote = f'{replay.SRV}/bootstrap-alternative/{case}/pulse'
        actor = '/approved/actor.py'
        cfg = remote + '/runtime.config'
        scheduler = dict(pid=14, start_ticks=100, argv=['/pinned/ias'], sha256=DIGEST)
        supplied = ['pulse', case, mode, '14', '100', DIGEST]
        supervisor = dict(pid=301, ppid=1, start_ticks=11, pgrp=301, session=301, cpu=0, cpus=[0],
                          policy='SCHED_OTHER', argv=['/usr/bin/python3', actor, *supplied])
        prop = dict(Id=unit, LoadState='loaded', ActiveState='active', MainPID='301', Type='exec',
                    ControlGroup=group, KillMode='control-group', SendSIGKILL='yes', Restart='no',
                    RuntimeMaxUSec='1min', TimeoutStopUSec='3s')
        program = lambda path: dict(path=path, sha256=DIGEST, header_sha256=DIGEST)
        files = dict(runtime=program(replay.RUNTIME), memcached=program(replay.CACHE),
                     scheduler=program(scheduler['argv'][0]))
        threads = {str(pid): dict(pid=pid, cpu=cpu, cpus=[cpu], policy='SCHED_OTHER')
                   for pid, cpu in [(14, 3), (15, 3 if mode == 'shared' else 2)]}
        live = dict(scheduler, executable=files['scheduler'], threads=threads, cpu=3,
                    opt_in=['CALADAN_SHARE_CONTROL=1'] if mode == 'shared' else [],
                    app_cpus=sorted(replay.CPU[mode]))
        anchor = 2 * replay.PULSE_NS
        source = dict(first=dict(host_ns=anchor), sample_line=b'{}',
                      receipt=dict(argv=['--uid=12', '--gid=12'], env={'LANG': 'C'}))
        worker = dict(folder=f'{replay.SRV}/ias/{case}', line='{}\n',
                      sha256=replay.hash_bytes(b'{}\n'), row=source['first'], observed_host_ns=anchor+1)
        events = [event(i, anchor, boot_cpu, group) for i in range(1, 7)]
        receipt = dict(schema_version=1, mode=mode, action='pulse', case=case, boot=replay.BOOTS[0],
                       ok=True, error=None, signal=None, slots=[slot for slot, _ in events],
                       phase=dict(ksched=True, bdf='0000:41:00.0', ipv4=[]), supervisor=supervisor,
                       unit=dict(name=unit, cgroup=group, properties=prop, path='/sys/fs/cgroup'+group,
                                 device=17, inode=19, cpus=[0, 2, 4], lineage=[supervisor]),
                       scheduler=live, config=dict(path=cfg, sha256=replay.hash_bytes(replay.TEMPLATE)),
                       argv=['taskset', '-c', str(boot_cpu), replay.RUNTIME, cfg,
                             '--interpreter_path='+replay.REMOTE+'/baseline/install/bin/ld.so',
                             '--glibc_path='+replay.REMOTE+'/baseline/install/lib/',
                             '--ld_path='+replay.SRV+'/deps/usr/lib/x86_64-linux-gnu',
                             '--uid=12', '--gid=12', '--port=47', '--', replay.CACHE, '-V'],
                       env=source['receipt']['env'], worker_input=worker, preceding_actor=None,
                       worker_receipt=None, armed_host_ns=anchor-1, finished_host_ns=anchor+7*replay.PULSE_NS,
                       software=dict(files=files, manifests=[dict(path=replay.SRV+'/'+name) for name in
                                     (['software.json', 'share-software.json'] if mode == 'shared'
                                      else ['software.json'])]))
        argv = ['sudo', '-n', 'systemd-run', '--quiet', '--wait', '--collect', '--unit='+unit[:-8],
                '--property=RuntimeMaxSec=60s', '--property=KillMode=control-group',
                '--property=TimeoutStopSec=3s', '/usr/bin/taskset', '-c', '0', '/usr/bin/python3',
                actor, *supplied]
        (folder / 'command.json').write_bytes(encode(dict(unit=unit, remote=remote, argv=argv, ssh_argv=argv)))
        (folder / 'supervisor.log').write_bytes(b'')
        for i, (name, when) in enumerate(zip(('before', 'after', 'after-transfer'),
                                             (anchor-2, anchor+8*replay.PULSE_NS, anchor+9*replay.PULSE_NS))):
            state = dict(LoadState='not-found', ActiveState='inactive', SubState='dead',
                         MainPID='0', ControlGroup='', InvocationID='')
            (folder / f'{name}.json').write_bytes(encode(dict(boot=replay.BOOTS[0], unit=unit, state=state,
                populated=False, exists=i > 0, systemctl_exit=0, host_ns=when, wall_ns=when, events=[])))

        def reduce(skip=None, status=0):
            members = {'actor.json': encode(receipt), 'runtime.config': replay.TEMPLATE}
            members.update({f'slot-{i}.log': log for i, (_, log) in enumerate(events, 1)})
            archive = folder / 'evidence.tar.gz'
            with tarfile.open(archive, 'w:gz') as stream:
                for name, data in members.items():
                    if name != skip:
                        member = tarfile.TarInfo(name)
                        member.size = len(data)
                        stream.addfile(member, io.BytesIO(data))
            (folder / 'result.json').write_bytes(encode(dict(schema=1, exit=status, drained=True,
                issues=[], archive_sha256=replay.hash_file(archive))))
            pins = {str(path.relative_to(raw)): replay.hash_file(path) for path in folder.iterdir()}
            return replay.actor_role(folder, row, 'pulse', dict(actor=dict(path=actor)), scheduler,
                                     source, (anchor, anchor+8*replay.PULSE_NS), pins,
                                     {replay.RUNTIME: DIGEST, replay.CACHE: DIGEST})

        self.assertEqual(len(reduce()['events']), 6)
        with self.assertRaisesRegex(ValueError, 'archive members'):
            reduce('slot-4.log')
        with self.assertRaisesRegex(ValueError, 'nonzero'):
            reduce(status=1)
        receipt['argv'][2] = '4' if boot_cpu == 2 else '2'
        with self.assertRaisesRegex(ValueError, 'bootstrap'):
            reduce()


def synthetic_cells(stage):
    cells = []
    for row in rows_for(stage):
        arm = replay.arm_of(row)
        item = dict(row=row, arm=arm, gate=True, operational_gate=True)
        if row['role'] != 'alone':
            mib = 100 if row['role'] == 'dedicated' else dict(stock4=58, stock2=66, shared4=81)[arm]
            item['worker'] = dict(mib_per_s=mib)
        if row['role'] != 'dedicated':
            item['cache'] = dict(metrics=dict(first_p99_us=170, all_p99_us=95))
        cells.append(item)
    return cells


class DecisionTests(unittest.TestCase):
    def test_scopes_and_effect_statistics(self):
        cells = synthetic_cells('held')
        effect = replay.report_effect(cells)
        self.assertEqual(effect['practical']['qualifying_blocks'], 5)
        self.assertEqual(effect['placement']['qualifying_blocks'], 3)
        self.assertEqual(effect['practical']['mean_normalized_delta'], .15)
        self.assertEqual(effect['practical']['paired_pct95'], [.15, .15])
        self.assertTrue(effect['practical']['promote'])
        stock4 = next(cell for cell in cells if cell['arm'] == 'stock4' and cell['row']['role'] == 'pulse')
        stock4['gate'] = False
        effect = replay.report_effect(cells)
        self.assertTrue(effect['practical']['promote'])
        self.assertEqual(effect['placement']['qualifying_blocks'], 2)
        self.assertEqual(effect['placement']['per_block'][0]['baseline_mib_per_s'], 58)
        self.assertIsNone(effect['placement']['per_block'][0]['normalized_delta'])
        stock2 = next(cell for cell in cells if cell['arm'] == 'stock2' and cell['row']['role'] == 'alone')
        stock2['gate'] = False
        stock2['cache']['metrics']['first_p99_us'] = 300
        effect = replay.report_effect(cells)
        self.assertFalse(effect['practical']['promote'])
        self.assertEqual(effect['practical']['qualifying_blocks'], 4)
        self.assertEqual(effect['blocks'][0]['arms']['stock2']['first_p99_us_range'], [170, 300])

    def test_mean_threshold_and_positive_lower_bound(self):
        cells = synthetic_cells('held')
        shared = [cell for cell in cells if cell['arm'] == 'shared4' and cell['row']['role'] == 'pulse']
        for cell in shared:
            cell['worker']['mib_per_s'] = 76
        self.assertTrue(replay.report_effect(cells)['practical']['promote'])
        for cell in shared:
            cell['worker']['mib_per_s'] = 75
        self.assertFalse(replay.report_effect(cells)['practical']['promote'])
        for cell, mib in zip(shared, [20, 20, 120, 120, 120]):
            cell['worker']['mib_per_s'] = mib
        effect = replay.report_effect(cells)['practical']
        self.assertGreaterEqual(effect['mean_normalized_delta'], .10)
        self.assertLessEqual(effect['paired_pct95'][0], 0)
        self.assertFalse(effect['promote'])

    def test_cli_rejects_unapproved_input_tree_and_existing_output(self):
        with TemporaryDirectory() as directory:
            here = Path(directory).resolve()
            output = here / 'output.json'
            argv = [str(here/'unknown'), 'held', '--plan-sha256', DIGEST, '--output', str(output)]
            with patch('sys.stdout', new=io.StringIO()):
                self.assertEqual(replay.main(argv), 1)
            self.assertIn('canonical closed', json.loads(output.read_bytes())['error'])
            with patch('sys.stderr', new=io.StringIO()), self.assertRaises(SystemExit):
                replay.main(argv)


class PilotReplayTests(unittest.TestCase):
    def test_pilot_operational_endpoint_and_outcome_file_scope(self):
        with TemporaryDirectory() as work:
            raw = Path(work).resolve()
            directory = raw / 'junction-focus' / replay.STUDY / STAMPS['held']
            run = directory / 'pilot'
            run.mkdir(parents=True)
            hashes = write_plans(directory)
            pins = {}
            for name in ('inventory-before.json', 'inventory-after.json'):
                file = run / name
                file.write_bytes(encode({host: dict(processes=[], policies=[]) for host in ('server', 'client')}))
                pins[str(file.relative_to(raw))] = replay.hash_file(file)
            cells = synthetic_cells('pilot')
            cells[2].update(gate=False, full_slo_gate=False)
            indexed = {cell['row']['case']: cell for cell in cells}
            seal = directory/'stage-seal.json'
            manifest = dict(schema=1, stage='pilot', study=replay.STUDY, plan_sha256=hashes['pilot'], complete=True,
                            held_plan_sha256=hashes['held'], seal_sha256=replay.hash_file(seal),
                            started_ns=5, finished_ns=10, admission_sha256=None, files=pins, error=None,
                            outcomes=[dict(case=case, complete=True) for case in indexed])
            path = directory / 'pilot-manifest.json'
            path.write_bytes(encode(manifest))

            def fixture(row, *args):
                return indexed[row['case']]

            with (patch.object(parent, 'RAW', raw),
                  patch.object(replay, 'deployment_proof', return_value={}),
                  patch.object(parent, 'primitives', return_value=()),
                  patch.object(parent, 'caps_from_schedule'),
                  patch.object(replay, 'replay_cell', side_effect=fixture)):
                result = replay.replay(directory, 'pilot', hashes['pilot'], held_plan_sha=hashes['held'])
                self.assertTrue(result['passed'])
                self.assertFalse(result['slo_gates_passed'])
                self.assertFalse(result['cells'][2]['full_slo_gate'])
                with self.assertRaisesRegex(ValueError, 'prospective receipt'):
                    replay.replay(directory, 'pilot', hashes['pilot'], held_plan_sha=DIGEST)
                cells[2]['operational_gate'] = False
                self.assertFalse(replay.replay(directory, 'pilot', hashes['pilot'],
                                               held_plan_sha=hashes['held'])['passed'])
                manifest['files']['capacity/unrelated-primary/0.csv'] = DIGEST
                path.write_bytes(encode(manifest))
                result = replay.replay(directory, 'pilot', hashes['pilot'], held_plan_sha=hashes['held'])
                self.assertIn('unexpected evidence path', result['integrity_errors'][0])
                self.assertEqual(len(result['cells']), 7)
                self.assertFalse(result['passed'])

                del manifest['files']['capacity/unrelated-primary/0.csv']
                cells[2]['operational_gate'] = True
                path.write_bytes(encode(manifest))
                result = replay.replay(directory, 'pilot', hashes['pilot'], held_plan_sha=hashes['held'])
                report = directory/'pilot-replay.json'
                report.write_bytes(encode(result))
                pilot = json.loads((directory / 'pilot-plan.json').read_bytes())
                manifest_sha = replay.hash_file(path)
                admission = dict(schema=1, passed=True, pilot_plan_sha256=hashes['pilot'],
                                 pilot_manifest_sha256=manifest_sha, held_plan_sha256=hashes['held'],
                                 study=replay.STUDY, method='bootstrap-alternative-operational-v1',
                                 seal_sha256=replay.hash_file(seal), pilot_replay_sha256=replay.hash_file(report), admitted_ns=11)
                admission_path = directory / 'pilot-admission.json'

                def verify_admission(value):
                    admission_path.write_bytes(encode(value))
                    held = dict(started_ns=12, admission_sha256=replay.hash_file(admission_path))
                    return replay.held_admission(directory, held, hashes['held'], pilot, hashes['pilot'])

                self.assertEqual(verify_admission(admission)['admitted_ns'], 11)
                for change in ({'admitted_ns': 10}, {'admitted_ns': 13}, {'passed': 1},
                               {'held_plan_sha256': DIGEST}, {'extra': True}):
                    with self.assertRaisesRegex(ValueError, 'pilot admission'):
                        verify_admission(admission | change)


class PilotEvidenceTests(unittest.TestCase):
    """Exercise stage and cell custody with synthetic scheduler and receipt files."""

    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.raw = self.work / 'raw'
        self.directory = self.raw / 'junction-focus' / replay.STUDY / STAMPS['held']
        self.run = self.directory / 'pilot'
        self.run.mkdir(parents=True)
        self.rows = rows_for('pilot')
        self.pins = {}
        self.outcomes = []
        frozen = {mode: dict(sha256=DIGEST, argv=[mode]) for mode in ('hw50', 'shared')}
        hardware = {'client': {'pins': {'/test/mc_coordinated': DIGEST}}}
        self.hashes = write_plans(self.directory, scheduler=frozen, hardware=hardware)
        self.idle(self.run)
        for index, row in enumerate(self.rows):
            cell = self.run / 'cells' / row['case']
            epoch_dir = self.run / 'epochs' / (row['epoch'] or row['case'])
            shared = row['mode'] == 'shared'
            pid = 420 if shared else 400
            scheduler = dict(pid=pid, start_ticks=17, boot=replay.BOOTS[0], **frozen[row['mode']])
            threads = [dict(tid=pid, start_ticks=17, affinity=[3]),
                       dict(tid=pid + 1, start_ticks=18, affinity=[3 if shared else 2])]
            snapshot = dict(pid=pid, start_ticks=17, threads=threads, before_ns=10, after_ns=11)
            for name in ('ias-before.json', 'ias-after.json'):
                self.seal(cell / name, snapshot)
            if row['epoch']:
                self.seal(cell / 'scheduler.json', scheduler)
            if row['role'] == 'alone':
                for name in ('0.tsv', '0.csv'):
                    self.seal(self.raw / 'capacity' / row['case'] / name, 'synthetic cache input')
            if not epoch_dir.is_dir():
                self.idle(epoch_dir)
                self.seal(epoch_dir / 'result.json', self.epoch_closure(row, {}))
            started = 10 + index
            self.seal(cell / 'intent.json', dict(row, plan_sha256=self.hashes['pilot'], started_ns=started))
            self.outcomes.append(dict(case=row['case'], complete=True))
            self.seal_result(index, dict(schema=1, row=row, files={}, intent_ns=started,
                                         finished_ns=20, error=None))
            if shared and row['role'] == 'alone':
                self.shared_epoch = epoch_dir
                self.phase = epoch_dir / 'phase-proof.json'
                self.mapping = self.raw / 'junction-focus' / 'shared-live-mapping-19.json'
                self.seal(self.phase, dict(mapping=self.mapping.name))
                self.mapping_record = dict(pid=pid, record=f'mapping-{pid}-19.json', verified_backing_files=64,
                                           start_ticks='17', opt_in=True, threads={
                                               str(t['tid']): dict(start_ticks=t['start_ticks'],
                                                                   affinity=[3], cpu=3, policy=0)
                                               for t in threads})
                self.seal_mapping(self.mapping_record)
        for owner, name, options in (
            (parent, 'RAW', dict(new=self.raw)),
            (replay, 'deployment_proof', dict(return_value={})),
            (parent, 'primitives', dict(return_value=())),
            (parent, 'caps_from_schedule', {}),
            (replay, 'check_cache_inputs', {}),
            (parent, 'cache_record', dict(side_effect=self.cache)),
            (parent, 'worker_source', dict(side_effect=self.worker)),
            (parent, 'foreground_samples', dict(return_value={})),
            (parent, 'protected', dict(return_value=dict(gate=True))),
            (replay, 'actor_role', dict(return_value=dict(events=[]))),
        ):
            self.enterContext(patch.object(owner, name, **options))

    def seal(self, path, record):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(encode(record))
        key = str(path.relative_to(self.raw))
        self.pins[key] = replay.hash_file(path)
        return key

    def idle(self, folder):
        inventory = {host: dict(processes=[], policies=[]) for host in ('server', 'client')}
        for name in ('inventory-before.json', 'inventory-after.json'):
            self.seal(folder / name, inventory)

    def seal_result(self, index, receipt):
        row = self.rows[index]
        path = self.run / 'cells' / row['case'] / 'result.json'
        key = self.seal(path, receipt)
        self.outcomes[index].update(path=key, sha256=self.pins[key])
        return path

    def epoch_closure(self, row, files):
        return dict(schema=1, mode=row['mode'], epoch=row['epoch'], finished_ns=22, files=files)

    def seal_mapping(self, record):
        key = self.seal(self.mapping, record)
        row = self.rows[-1]
        self.seal(self.shared_epoch / 'result.json', self.epoch_closure(row, {key: self.pins[key]}))

    def cache(self, row, *_args):
        start = 100 + 100 * self.rows.index(row)
        client = dict(client_sha256=DIGEST, start_wall_ns=start, end_wall_ns=start + 60)
        public = dict(gate=True, window_ns=[start, start + 60], outer_window_ns=[start, start + 60],
                      client=client, metrics=dict(first_p99_us=170))
        return dict(public=public, span=[start, start + 80], samples=[], pid=910)

    def worker(self, row, *_args):
        start = 100 + 100 * self.rows.index(row)
        return dict(public=dict(host_start_ns=start + 5, first_verified_ns=start + 15,
                                last_verified_ns=start + 40, host_end_ns=start + 50, mib_per_s=50))

    def reduce(self):
        manifest = dict(schema=1, stage='pilot', study=replay.STUDY, plan_sha256=self.hashes['pilot'], complete=True,
                        seal_sha256=replay.hash_file(self.directory/'stage-seal.json'), held_plan_sha256=self.hashes['held'],
                        started_ns=5, finished_ns=25, admission_sha256=None, files=self.pins, error=None,
                        outcomes=self.outcomes)
        (self.directory / 'pilot-manifest.json').write_bytes(encode(manifest))
        with TemporaryDirectory(dir=self.work) as output_dir:
            output = Path(output_dir) / 'report.json'
            argv = [str(self.directory), 'pilot', '--plan-sha256', self.hashes['pilot'],
                    '--held-plan-sha256', self.hashes['held'], '--output', str(output)]
            with patch('sys.stdout', new=io.StringIO()):
                status = replay.main(argv)
            return status, replay.read(output)

    def test_stock_scheduler_reuse_keeps_order_and_epoch_gates(self):
        status, result = self.reduce()
        cells = result['cells']
        self.assertEqual(status, 0, [cell['errors'] for cell in cells])
        self.assertEqual([c['scheduler']['pid'] for c in cells], [400] * 5 + [420] * 2)
        self.assertTrue(all(c['operational_gate'] for c in cells))
        changed = deepcopy(cells)
        changed[2]['scheduler']['start_ticks'] += 1
        self.assertIn('scheduler changed within paired epoch', replay.adjudicate_order(changed)[0])
        overlapped = deepcopy(cells)
        overlapped[1]['cache']['outer_window_ns'][0] = overlapped[0]['worker']['host_end_ns']
        self.assertIn('server case windows overlap/reorder', replay.adjudicate_order(overlapped)[0])
        reordered = deepcopy(cells)
        reordered[1]['started_ns'] = reordered[0]['started_ns']
        self.assertIn('reordered case intent', replay.adjudicate_order(reordered)[0])

    def test_shared_mapping_is_bound_to_its_epoch_and_threads(self):
        for corruption in (dict(pid=999), dict(start_ticks='18'), dict(record='mapping-999-19.json'),
                           dict(verified_backing_files=0), dict(opt_in=False),
                           dict(threads=self.mapping_record['threads'] | {
                               '421': dict(start_ticks=18, affinity=[2], cpu=2, policy=0)}),
                           dict(threads=self.mapping_record['threads'] | {
                               '421': dict(start_ticks=18, affinity=[3], cpu=3, policy=1)}),
                           dict(threads=self.mapping_record['threads'] | {
                               '421': dict(start_ticks=19, affinity=[3], cpu=3, policy=0)})):
            with self.subTest(corruption=corruption):
                self.seal_mapping(self.mapping_record | corruption)
                status, result = self.reduce()
                self.assertEqual(status, 1)
                self.assertTrue(all(c['operational_gate'] for c in result['cells'][:5]))
                for cell in result['cells'][5:]:
                    self.assertFalse(cell['operational_gate'])
                    self.assertIn('shared mapping', cell['error'])
                    self.assertTrue(cell['full_slo_gate'])

    def test_omitted_shared_mapping_and_unreferenced_common_file(self):
        self.seal(self.shared_epoch / 'result.json', self.epoch_closure(self.rows[-1], {}))
        status, result = self.reduce()
        self.assertEqual(status, 1)
        self.assertIn('absent from the epoch inventory', result['cells'][-1]['error'])
        for path in (self.mapping, self.phase):
            path.unlink()
            del self.pins[str(path.relative_to(self.raw))]
            status, result = self.reduce()
            self.assertEqual(status, 1)
            self.assertTrue(all(c['operational_gate'] for c in result['cells'][:5]))
            for cell in result['cells'][5:]:
                self.assertFalse(cell['operational_gate'])
                self.assertIn(path.name, cell['error'])
                self.assertTrue(cell['full_slo_gate'])
        self.pins['junction-focus/shared-live-mapping-999.json'] = DIGEST
        status, result = self.reduce()
        self.assertEqual(status, 1)
        self.assertEqual(result['integrity_errors'],
                         ['junction-focus/shared-live-mapping-999.json: unexpected evidence path or digest'])

    def test_malformed_receipt_keeps_all_cells_and_failed_slo(self):
        index = 2
        path = self.raw / self.outcomes[index]['path']
        receipt = replay.read(path)
        del receipt['error']
        self.seal_result(index, receipt)

        def late_cache(row, *args):
            cache = self.cache(row, *args)
            if row == self.rows[index]:
                cache['public'].update(gate=False, metrics=dict(first_p99_us=300))
            return cache

        with (patch.object(parent, 'cache_record', side_effect=late_cache),
              patch.object(parent, 'protected', side_effect=lambda row, *_: dict(gate=row != self.rows[index]))):
            status, result = self.reduce()
        self.assertEqual(status, 1)
        self.assertEqual([cell['row'] for cell in result['cells']], self.rows)
        cell = result['cells'][index]
        self.assertIn("KeyError: 'error'", cell['error'])
        self.assertFalse(cell['operational_gate'])
        self.assertFalse(cell['full_slo_gate'])
        self.assertFalse(cell['protected_slo_gate'])
        self.assertEqual(cell['cache']['metrics']['first_p99_us'], 300)
        self.assertTrue(all(c['gate'] for i, c in enumerate(result['cells']) if i != index))


if __name__ == '__main__':
    unittest.main()

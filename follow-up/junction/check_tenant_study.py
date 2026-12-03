"""Offline method and acquisition checks. Run with the standard Python library."""
import copy
import contextlib
import tarfile
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.dont_write_bytecode = True
import tenant_study as study


PILOT, HELD = 'jf-chp-fit-1', 'jf-cha-fit-1'
DEPLOYMENT = {'created_ns': 10, 'stamps': {'pilot': PILOT, 'held': HELD}}
DEPLOYMENT_SHA = 'a' * 64
PILOT_SHA, MANIFEST_SHA, HELD_SHA = ('b' * 64, 'c' * 64, 'd' * 64)
SCHEDULES = {str(seed): 'e' * 64 for values in study.SEEDS.values() for seed in values}
ADMISSION = {
    'schema': 1, 'passed': True, 'pilot_plan_sha256': PILOT_SHA,
    'pilot_manifest_sha256': MANIFEST_SHA, 'held_plan_sha256': HELD_SHA,
    'admitted_ns': 50,
}
SCHEDULER = {'pid': 123, 'start_ticks': 456, 'boot': 'server-boot', 'sha256': 'f' * 64}
BOOT = SCHEDULER['boot']


class FrozenMethod(unittest.TestCase):
    def test_pilot_uses_its_own_seed_and_common_stock_guest(self):
        rows = study.order('pilot', PILOT)
        self.assertEqual([r['role'] for r in rows], ['dedicated', 'alone', 'pulse', 'alone', 'pulse'])
        self.assertEqual([r['mode'] for r in rows], ['hw50', 'hw50', 'hw50', 'shared', 'shared'])
        self.assertEqual({r['seed'] for r in rows}, {80611})
        self.assertEqual({r['ded'] for r in rows}, {rows[0]['case']})
        self.assertTrue(all(r['case'].startswith(PILOT + '-') for r in rows))

    def test_five_blocks_cross_order_and_share_stock_denominators(self):
        rows = study.order('held', HELD)
        self.assertEqual(len(rows), 35)
        self.assertEqual(len({r['case'] for r in rows}), 35)
        self.assertEqual({r['seed'] for r in rows}, set(range(80621, 80626)))
        orders = []
        for block in range(1, 6):
            same = [r for r in rows if r['block'] == block]
            den = same[0 if block % 2 else -1]
            self.assertEqual(den['role'], 'dedicated')
            self.assertEqual(den['mode'], 'hw50')
            self.assertEqual({r['ded'] for r in same}, {den['case']})
            cache = [r for r in same if r['epoch']]
            orders.append((cache[0]['mode'], next(r['role'] for r in cache if r['role'] != 'alone')))
            for start in (0, 3):
                arm = cache[start:start + 3]
                alone = arm[0 if block % 2 else -1]
                self.assertEqual(alone['role'], 'alone')
                self.assertEqual({r['alone'] for r in arm}, {alone['case']})
                self.assertEqual({r['role'] for r in arm}, {'alone', 'quiet', 'pulse'})
        self.assertEqual(orders, [('hw50', 'quiet'), ('shared', 'quiet'), ('hw50', 'pulse'),
                                  ('shared', 'pulse'), ('hw50', 'quiet')])

    def test_plan_rejects_wrong_seeds_order_or_policy(self):
        plan = study.plan_for('held', DEPLOYMENT, DEPLOYMENT_SHA, SCHEDULES)
        study.check_plan(plan, 'held', DEPLOYMENT, DEPLOYMENT_SHA, SCHEDULES)
        for label in ('schedule', 'omission', 'seed', 'duplicate', 'order', 'type', 'treatment'):
            with self.subTest(label=label):
                changed = copy.deepcopy(plan)
                if label == 'schedule':
                    changed['schedules']['80621'] = '9' * 64
                elif label == 'omission':
                    changed['rows'].pop()
                elif label == 'seed':
                    changed['rows'][1]['seed'] = 80611
                elif label == 'duplicate':
                    changed['rows'][3] = changed['rows'][2]
                elif label == 'order':
                    changed['rows'][:2] = reversed(changed['rows'][:2])
                elif label == 'type':
                    changed['rows'][0]['block'] = True
                else:
                    changed['method']['be_qdelay_us'] = 10
                with self.assertRaises(ValueError):
                    study.check_plan(changed, 'held', DEPLOYMENT, DEPLOYMENT_SHA, SCHEDULES)

    def test_stamp_namespace(self):
        for stamp in ('jf-CHP-x', 'jf-cha-x', 'jf-chp-x/other', 'jf-chp-a_b', 'jf-chp-a--b', 'jf-chp-'):
            with self.subTest(stamp=stamp), self.assertRaises(ValueError):
                study.stamp(stamp, 'pilot')

    def test_admission_is_typed_hash_bound_and_prospective(self):
        study.check_admission(ADMISSION, PILOT_SHA, MANIFEST_SHA, HELD_SHA, 40, 60)
        for key, value in (('schema', True), ('passed', 1), ('passed', False),
                           ('pilot_plan_sha256', HELD_SHA), ('pilot_manifest_sha256', PILOT_SHA),
                           ('held_plan_sha256', PILOT_SHA), ('admitted_ns', 40), ('admitted_ns', 61)):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                study.check_admission(ADMISSION | {key: value}, PILOT_SHA, MANIFEST_SHA, HELD_SHA, 40, 60)

    def test_guard_uses_both_cutoffs_and_reserves_deferred_launch(self):
        study.guard(100, 200, 65, now=80, launch_margin=15)
        for now, seconds, margin in ((100, 5, 0), (85, 10, 15), (90, 110, 0), (float('nan'), 3, 0)):
            with self.subTest(now=now, seconds=seconds), self.assertRaises(TimeoutError):
                study.guard(100, 200, seconds, now=now, launch_margin=margin)


def unloaded(unit, *, exists, host_ns=100):
    return dict(boot=BOOT, unit=unit, populated=False, events=[], exists=exists, host_ns=host_ns,
                wall_ns=100_000_000_000, systemctl_exit=0, state=dict(LoadState='not-found', ActiveState='inactive', SubState='dead', InvocationID='',
                                                     MainPID='0', ControlGroup=''))


def role_fixture(cell, case, role, *, exit_code=0):
    folder = cell / role
    folder.mkdir()
    unit = f'junction-churn-{case}-{role}.service'
    archive = folder / 'evidence.tar.gz'
    payload = json.dumps(dict(ok=True, case=case, action=role, boot=BOOT,
                              slots=[dict(number=n, ok=True) for n in range(1, 2 if role=='sentinel' else 7)])).encode()
    with tarfile.open(archive,'w:gz') as tf:
        member=tarfile.TarInfo('./actor.json')
        member.size=len(payload)
        tf.addfile(member,io.BytesIO(payload))
    study.save(folder / 'command.json', {'unit': unit})
    study.save(folder / 'before.json', unloaded(unit, exists=False))
    study.save(folder / 'after.json', unloaded(unit, exists=True, host_ns=200))
    study.save(folder / 'after-transfer.json', unloaded(unit, exists=True, host_ns=300))
    study.save(folder / 'result.json', {'schema': 1, 'exit': exit_code, 'drained': True,
                                       'archive_sha256': study.digest(archive),
                                       'issues': [] if exit_code == 0 else ['actor exit was not zero']})
    return folder


class Custody(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        self.remote = SimpleNamespace(server={'boot': BOOT}, svcroot='/test/followup', raw=self.directory,
                                      LAUNCH_AT=150, STOP_AT=300, run_single='mock guarded remote command')
        self.deps = SimpleNamespace(R=self.remote)
        self.pulse = next(r for r in study.order('pilot', PILOT) if r['role'] == 'pulse')

    def test_unit_command_is_identity_bound_and_bounded(self):
        actor = '/test/followup/tenant_actor.py'
        unit, args = study.actor_command(actor, self.pulse, 'pulse', SCHEDULER)
        self.assertEqual(unit, 'junction-churn-jf-chp-fit-1-b1-hw50-pulse-pulse.service')
        self.assertEqual(args, ['sudo', '-n', 'systemd-run', '--quiet', '--wait', '--collect',
                                '--unit=' + unit.removesuffix('.service'), '--property=RuntimeMaxSec=60s',
                                '--property=KillMode=control-group', '--property=TimeoutStopSec=3s',
                                '/usr/bin/taskset', '-c', '0', '/usr/bin/python3', actor, 'pulse',
                                self.pulse['case'], 'hw50', '123', '456', SCHEDULER['sha256']])
        with self.assertRaises(ValueError):
            study.actor_command(actor, self.pulse, 'quiet', SCHEDULER)

    def test_incomplete_pulse_and_sentinel_evidence(self):
        case = self.pulse['case']
        role_fixture(self.directory, case, 'pulse')
        self.assertFalse(study.roles_complete(self.deps, self.directory, self.pulse))
        sentinel = role_fixture(self.directory, case, 'sentinel')
        self.assertTrue(study.roles_complete(self.deps, self.directory, self.pulse))
        (sentinel / 'evidence.tar.gz').write_bytes(b'transfer corruption')
        self.assertFalse(study.roles_complete(self.deps, self.directory, self.pulse))

    def test_nonzero_actor_exit_is_retained_but_cannot_pass(self):
        case = self.pulse['case']
        role_fixture(self.directory, case, 'pulse', exit_code=1)
        role_fixture(self.directory, case, 'sentinel')
        self.assertTrue(study.roles_complete(self.deps, self.directory, self.pulse, require_success=False))
        self.assertFalse(study.roles_complete(self.deps, self.directory, self.pulse))

    def test_late_or_reused_actor_never_dispatches(self):
        actor = study.ActorRun(self.deps, self.directory, self.pulse, 'pulse',
                               {'path': '/test/actor.py'}, SCHEDULER)
        with patch.object(actor, 'probe', return_value=unloaded(actor.unit, exists=True)):
            with self.assertRaisesRegex(ValueError, 'already exists'):
                actor.prepare()
        self.assertFalse(actor.dispatched)
        sentinel = study.ActorRun(self.deps, self.directory, self.pulse, 'sentinel',
                                  {'path': '/test/actor.py'}, SCHEDULER)
        with patch.object(sentinel, 'probe', return_value=unloaded(sentinel.unit, exists=False)):
            with self.assertRaisesRegex(ValueError, 'precedes'):
                sentinel.prepare(before_host_ns=100)
        self.assertFalse(sentinel.dispatched)
        with patch.object(study.time, 'time', return_value=150), patch.object(study.subprocess, 'Popen') as spawn:
            with self.assertRaises(TimeoutError):
                sentinel.start()
        spawn.assert_not_called()

    def test_negative_role_capture_uses_only_its_owned_archive(self):
        actor = study.ActorRun(self.deps, self.directory, self.pulse, 'pulse',
                               {'path': '/test/actor.py'}, SCHEDULER)
        actor.dispatched, actor.latest = True, 100
        actor.proc = Mock()
        actor.proc.wait.return_value = 1

        def capture(host, remote, dest):
            self.assertEqual(host, self.remote.server)
            self.assertEqual(remote, self.remote.svcroot + '/churn/' + self.pulse['case'] + '/pulse')
            dest.write_bytes(b'negative actor archive')

        self.remote.capture_role = capture
        with patch.object(actor, 'probe', return_value=unloaded(actor.unit, exists=True)) as probe:
            actor.finish()
        self.assertEqual(probe.call_count, 2)
        result = study.read(actor.folder / 'result.json')
        self.assertEqual(result['exit'], 1)
        self.assertTrue(result['drained'])
        self.assertEqual(result['archive_sha256'], study.digest(actor.folder / 'evidence.tar.gz'))
        actor.proc.kill.assert_not_called()

    def test_unit_empty_on_verified_boot_only(self):
        unit = 'junction-churn-fixture.service'
        proof = unloaded(unit, exists=True)
        self.assertTrue(study.empty_unit(proof, BOOT, unit))
        for change in ({'boot': 'rebooted'}, {'populated': True}, {'unit': 'other.service'}, {'systemctl_exit':3},
                       {'state':{k:v for k,v in proof['state'].items() if k!='SubState'}}):
            self.assertFalse(study.empty_unit(proof | change, BOOT, unit))

    def test_evidence_is_write_once_and_strict_json(self):
        path = self.directory / 'receipt.json'
        study.save(path, ADMISSION)
        with self.assertRaises(FileExistsError):
            study.save(path, ADMISSION | {'passed': False})
        self.assertEqual(study.read(path), ADMISSION)
        invalid = self.directory / 'invalid.json'
        invalid.write_text('{"passed": false, "passed": true}')
        with self.assertRaisesRegex(ValueError, 'duplicate JSON'):
            study.read(invalid)

    def test_incomplete_manifest_and_changed_pilot_evidence_rejected(self):
        folder = self.directory / 'study'
        run = folder / 'pilot'
        plan = study.plan_for('pilot', DEPLOYMENT, DEPLOYMENT_SHA, SCHEDULES)
        outcomes = []
        for row in plan['rows']:
            cell = study.begin_cell(run, row, PILOT_SHA)
            for role in study.ROLES[row['role']]:
                role_fixture(cell, row['case'], role)
            paths = []
            if row['epoch']:
                paths.extend([self.directory/'capacity'/row['case']/x for x in
                              ('0.csv','0.tsv','trial.json','digests.json','counts.json','group-result.json','analysis.json')])
                paths.extend([self.directory/'services'/row['epoch']/x for x in ('host.tar.gz','verified-server.json','controller-end.json')])
            if row['role'] != 'alone':
                paths.extend([self.directory/'ias/guests'/row['case']/x for x in ('evidence.tar.gz','command.json','exit.json')])
            for raw in paths:
                raw.parent.mkdir(parents=True,exist_ok=True)
                raw.write_bytes(b'fixture')
            if row['epoch']:
                ep=run/'epochs'/row['epoch']
                ep.mkdir(parents=True,exist_ok=True)
                if not (ep/'result.json').exists():
                    epoch_files=study.evidence_files(self.deps,self.directory/'services'/row['epoch'])
                    if row['mode']=='shared':
                        name='shared-live-mapping-123.json'
                        study.save(ep/'phase-proof.json', {'mapping':name})
                        mapping=self.directory/'junction-focus'/name
                        mapping.parent.mkdir(exist_ok=True)
                        mapping.write_bytes(b'placement')
                        epoch_files['junction-focus/'+name]=study.digest(mapping)
                    study.save(ep/'result.json',{'files':epoch_files})
            outcomes.append(study.record_cell(self.deps, cell, row, {'counts_ok':True,'client':{'raw':{'rows':96000}},
                       'guest':{'verified':{'verified_bytes':64 << 10}}}))
        manifest = dict(schema=1, stage='pilot', plan_sha256=PILOT_SHA, complete=True,
                        outcomes=outcomes, error=None, files=study.manifest_pins(self.deps, run))
        study.verify_pilot_manifest(self.deps, folder, plan, PILOT_SHA, manifest)
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            study.verify_pilot_manifest(self.deps, folder, plan, PILOT_SHA, manifest | {'complete': False})
        with self.assertRaisesRegex(ValueError, 'missing planned role files|omits evidence'):
            study.verify_pilot_manifest(self.deps, folder, plan, PILOT_SHA, manifest | {'files': {}})
        for prefix, name in [('capacity/', '0.csv'), ('services/', 'host.tar.gz'), ('ias/guests/', 'evidence.tar.gz'),
                             ('junction-focus/', 'shared-live-mapping-123.json')]:
            key = next(k for k in manifest['files'] if k.startswith(prefix) and k.endswith('/'+name))
            supplied = {k:v for k,v in manifest['files'].items() if k!=key}
            with self.assertRaisesRegex(ValueError, 'missing planned role files'):
                study.verify_pilot_manifest(self.deps, folder, plan, PILOT_SHA, manifest | {'files':supplied})
        transferred = run / 'cells' / self.pulse['case'] / 'pulse' / 'evidence.tar.gz'
        transferred.write_bytes(b'changed evidence')
        with self.assertRaises(ValueError):
            study.verify_pilot_manifest(self.deps, folder, plan, PILOT_SHA, manifest)


    def test_pulse_runs_with_regular_observer_then_counts_then_sentinel(self):
        row = self.pulse
        case, cell = self.directory / 'capacity-raw', self.directory / 'cell'
        case.mkdir()
        cell.mkdir()
        activity = []
        self.remote.clroot = '/test/client'
        self.remote.dump = study.save

        def stats(port):
            self.assertEqual(port, study.PORT)
            activity.append('counts')
            return {'pid': 'cache'}

        self.remote.stats = stats

        @contextlib.contextmanager
        def regular_observer(folder, ids, bg, mode, co, diag):
            self.assertEqual((mode, co, diag), ('hw50', True, None))
            activity.append('observer-entered')
            try:
                yield
            finally:
                activity.append('observer-exited')

        def capacity(ident, role, ports, rate, phase, seed, seconds, *, epochs, observer):
            self.assertEqual((ident, role, ports, rate, phase, seed, seconds),
                             (row['case'], 'isolated', [44141], 4000, 'sync', 80611, 24))
            self.assertEqual(epochs, ['cache-epoch'])
            with observer(case, [{}], None):
                activity.append('client')
            return case

        def actor_factory(deps, folder, actor_row, role, actor, scheduler):
            handle = Mock()
            handle.folder = role_fixture(folder, actor_row['case'], role)
            handle.start.side_effect = lambda: activity.append(role + '-start')
            handle.finish.side_effect = lambda: activity.append(role + '-finish')
            return handle

        receipt = dict(schedule_sha256=SCHEDULES['80611'], client_sha256='a' * 64,
                       start_wall_ns=100_000_000_000, end_wall_ns=125_000_000_000, origin_ns=10)
        self.deps.S = SimpleNamespace(observer=regular_observer, witness=lambda *_: True,
                                      summarize=lambda _: {'per_service': [{'n': 96000}]})
        self.deps.T = SimpleNamespace(case=capacity)
        self.deps.H = SimpleNamespace(_check_receipts=lambda *_: receipt,
                                      _check_raw=lambda *_: {'rows': 96000})
        deployment = {'actor': {'path': '/test/actor.py'},
                      'hardware': {'client': {'pins': {'/test/client/mc_coordinated': 'a' * 64}}}}
        with patch.object(study, 'ActorRun', side_effect=actor_factory), \
             patch.object(study.time, 'time', return_value=100), \
             patch.object(study, 'verify_guest', return_value={'verified': {}}):
            result = study.capture_cache(self.deps, row, cell, 'cache-epoch', SCHEDULER,
                                         {'schedules': SCHEDULES}, deployment)
        self.assertTrue(result['counts_ok'])
        self.assertEqual(activity, ['counts', 'observer-entered', 'pulse-start', 'client',
                                    'observer-exited', 'pulse-finish', 'counts',
                                    'sentinel-start', 'sentinel-finish'])
        self.assertEqual(study.read(case / 'counts.json')['n'], 96000)


if __name__ == '__main__':
    unittest.main()

"""Exercise the offline replayer with a small, disposable release fixture."""
import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from textwrap import indent
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
import reproduce


B = reproduce.B
CACHE = reproduce.CACHE
FIG = Path('follow-up/report/figures')
DISPLAY = FIG / 'cache-display.json'
ASYNC = CACHE / 'async-sender/decision.json'
LAYOUT = CACHE / 'layout-probe'
LAYOUT_DECISION = LAYOUT / 'decision.json'
REPLAYER = Path('follow-up/report/reproduce.py')
RESULTS = Path('follow-up/waitrecv-service/results.py')
RUN = CACHE / 'runs/usr-diagnostic-r200000-s90571'
RUNS = (CACHE / 'runs/usr-diagnostic-r100000-s90571', RUN)
RAW = CACHE / 'runs/fixture-input'
TABLE = CACHE / 'analysis/curves.csv'
PLAN = Path('follow-up/report/replay-stages.json')

SMT_SCRIPT = Path('follow-up/junction/smt_operator.py')
SMT_FOCUS = B / 'junction-focus'
SMT = SMT_FOCUS / 'smt-operator'
SMOKE = 'jf-smt-feasibility'
SMOKE_OUTPUT = SMT / 'feasibility.json'
SMOKE_RAW = B / 'capacity' / (SMOKE + '-co') / 'exercise.txt'

# Stand-ins for the archived producers. They must write their checked outputs
# from scratch, and the downstream figure step verifies the bytes it consumes.
PRODUCER = """\
import hashlib
import json
from pathlib import Path
import sys

root = Path.cwd()
catalogue = json.loads(Path('follow-up/test-catalogue.json').read_text())
argv = [str(Path(__file__).relative_to(root)), *sys.argv[1:]]
stage, = [step for step in catalogue if step['argv'] == argv]
for name, text in stage['outputs'].items():
    dest = Path(name)
    assert not dest.exists(), name
    if name.endswith('/cache-display.json'):
        display = json.loads(text)
        for path, sha in display['source_sha256'].items():
            assert hashlib.sha256((Path(stage['cache']) / path).read_bytes()).hexdigest() == sha
    if 'raw' in stage:
        text = text.replace('RAW_VALUE', Path(stage['raw']).read_text().strip())
    if Path('follow-up/omit-output').is_file():
        if name == Path('follow-up/omit-output').read_text():
            continue
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(text.replace('RELEASE_ROOT', str(root)).encode())
"""

LAYOUT_SCORE = """\
import json
from pathlib import Path

def score(tag):
    path = Path('CACHE_ROOT') / 'runs' / tag / 'raw.json'
    return json.loads(path.read_text())
"""


SMT_INTERFACE = """\
import hashlib
import json
from pathlib import Path

raw = Path('RAW_ROOT')
HERE = Path('follow-up/junction')
OUT = raw / 'junction-focus'
DEST = OUT / 'smt-operator'
PROFILE = DEST / 'profile.json'
PLAN = DEST / 'held-plan.json'
STOCK = 'fixture-stock'
SECS = 24

def expected(mode):
    assert mode == 'smt'
    return ['fixture-scheduler']

def contract():
    return {'profile': hashlib.sha256(PROFILE.read_bytes()).hexdigest()}

def schedule(path, rate, secs, phase, ports, shape, seed):
    assert (rate, secs, phase, ports, shape, seed) == (4000, 24, 0, 1, 'sync', 79790)
    path.write_bytes(b'physical schedule')

def _check_receipts(folder, seed):
    assert seed == 79790
    data = (folder / 'exercise.txt').read_bytes()
    return {'schedule_sha256': hashlib.sha256(data).hexdigest(),
            'origin_ns': 10 if folder.name.endswith('-alone') else 30}

def _check_raw(folder, origin, schedule_digest):
    assert (folder / 'exercise.txt').read_bytes() == b'physical schedule'
    return {'first_release_ns': origin + 1, 'max_completion_ns': origin + 2}

def check_placement(name, mode, snapshot):
    assert name == 'jf-smt-feasibility' and mode == 'smt' and snapshot == {'cpu': 18}
    return {'placement': [18, 4]}

def dedicated_order(name, worker, block, mode):
    assert (worker, block, mode) == ('guest', 1, 'smt')
    return 1

def rows_for(name, mode):
    return [{'case': name + '-' + role, 'qualifies': True} for role in ('co', 'alone')]
"""


def legacy_stages():
    script = Path('follow-up/burst')
    first = B / 'analysis'
    cap = B / 'capacity-analysis-final'
    epoch = B / 'epoch-sensitivity/estimates.json'
    return [
        ([script / 'analyze.py', B / 'manifest.json', first],
         [first / f for f in ('arm_metrics.csv', 'block_effects.csv', 'effects.csv', 'metadata.json')]),
        ([script / 'epoch_sensitivity.py', B / 'manifest.json', first / 'block_effects.csv', epoch],
         [epoch]),
        ([script / 'compare_capacity.py', B, B / 'replay-capacity'],
         [cap / 'blocks.csv', cap / 'decisions.json']),
        ([script / 'confirmation.py', 'analyze'],
         [B / 'confirmation/arms.csv', B / 'confirmation/contrasts.csv']),
        ([script / 'wire_metrics.py'], [B / 'wire/wire-fixture/coverage.json', B / 'wire/positions.csv']),
        ([script / 'field_campaign.py', 'analyze'], [B / 'etc-analysis/blocks.csv', B / 'etc-analysis/pooled.csv']),
        (['follow-up/report/figures.py', B, FIG],
         [FIG / (name + '.pdf') for name in ('first-probe', 'packet-positions', 'ordinary-sharing', 'field-model')]),
    ]


class ReproductionTest(unittest.TestCase):
    def put(self, path, text):
        target = self.source / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode())

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name).resolve() / 'fixture release'
        self.original_root = self.source.parent / 'original release'
        self.out = self.source.parent / 'scratch'
        self.enterContext(patch.object(reproduce, 'ROOT', self.source))
        self.put(reproduce.E / 'operations/current-placement.json', '{}\n')
        self.put(RAW, '17\n')
        stages_text = (Path(__file__).resolve().parents[2] / PLAN).read_text()
        self.put(PLAN, stages_text)
        catalogue = []

        def add_stage(argv, expected):
            body = PRODUCER
            if Path(argv[0]) == SMT_SCRIPT:
                body = SMT_INTERFACE.replace('RAW_ROOT', str(B)) + '\nif __name__ == "__main__":\n' + indent(PRODUCER, '    ')
            self.put(argv[0], body)
            outputs = {}
            stage = dict(argv=list(map(str, argv)), outputs=outputs, cache=str(CACHE))
            for path in expected:
                text = f'regenerated {path}\n'
                absent = f"RELEASE_ROOT/{CACHE}/runs/other/cpu-finish.json"
                if path == TABLE:
                    text = f"p99_us,cpu_error\r\n71,[Errno 2] No such file or directory: '{absent}'\r\n"
                if path == ASYNC:
                    text = json.dumps({'trials': [
                        {'p99_us': 17},
                        {'valid': False, 'error': f"[Errno 2] No such file or directory: '{absent}'"},
                    ]}).replace('17', 'RAW_VALUE', 1) + '\n'
                    stage['raw'] = str(RAW)
                if path == DISPLAY:
                    keys = ['analysis/curves.csv',
                            *[str((run / 'diagnostic.json').relative_to(CACHE)) for run in RUNS]]
                    hashes = {key: reproduce.digest(self.source / CACHE / key) for key in keys}
                    text = json.dumps({'source_sha256': hashes}) + '\n'
                self.put(path, text.replace('RELEASE_ROOT', str(self.original_root)).replace('RAW_VALUE', '17'))
                replica = B / 'replay-capacity' / path.name if path.parent == B / 'capacity-analysis-final' else path
                outputs[str(replica)] = text
            catalogue.append(stage)

        for argv, expected in legacy_stages():
            add_stage(argv, expected)
        for step in json.loads(stages_text):
            if step['name'] == 'smt-smoke':
                self.add_smt_smoke_fixture()
            elif step['name'] == 'cache-layout-probe':
                self.add_layout_fixture()
            elif 'diagnostic_manifest' in step:
                for run in RUNS:
                    add_stage([*step['argv'], run.name], [run / name for name in step['expected']])
            else:
                add_stage(step['argv'], list(map(Path, step['expected'])))
        self.put('follow-up/test-catalogue.json', json.dumps(catalogue))

    def add_smt_smoke_fixture(self):
        def save(path, value):
            self.put(path, json.dumps(value, indent=2) + '\n')
            return reproduce.digest(self.source / path)

        bitmap = SMT_SCRIPT.with_name('smt_bitmap.py')
        self.put(bitmap, 'fixture allocation bitmap\n')
        shared = save(SMT_FOCUS / 'share-profile.json', {'profile': 'shared'})
        profile = save(SMT / 'profile.json', dict(stock_elf='fixture-stock', argv=['fixture-scheduler'],
                       bitmap_sha=reproduce.digest(self.source / bitmap), shared_sha=shared, inputs={}, pins={}))
        save(SMT / 'held-plan.json', dict(contract={'profile': profile}, sealed_ns=15))
        identifiers = dict(mode='smt', plan=profile, block=1, seed=79790)
        save(SMT / (SMOKE + '-intent.json'), dict(started_ns=10, **identifiers))
        save(SMT / (SMOKE + '-closed.json'), dict(finished_ns=12, plan=profile))
        before = save(SMT / (SMOKE + '-before.json'), {'cpu': 18})
        after = save(SMT / (SMOKE + '-after.json'), {'cpu': 18})
        proof = {'placement': [18, 4]}
        receipt = save(SMT / (SMOKE + '.json'),
                       dict(**identifiers, started_ns=10, finished_ns=12, placement=proof,
                            before_sha=before, after_sha=after))
        rows = [{'case': SMOKE + '-' + role, 'qualifies': True} for role in ('co', 'alone')]
        save(SMOKE_OUTPUT, dict(rows=rows, proof=proof, receipt=receipt))
        self.put(SMOKE_RAW, 'physical schedule')
        self.put(B / 'capacity' / (SMOKE + '-alone') / 'exercise.txt', 'physical schedule')

    def add_layout_fixture(self):
        self.put(REPLAYER, Path(reproduce.__file__).read_text())
        self.put(RESULTS, LAYOUT_SCORE.replace('CACHE_ROOT', CACHE.as_posix())
                 + '\nif __name__ == "__main__":\n' + indent(PRODUCER, '    '))
        plan = {'rate': 200000, 'mode': 'stock', 'layout_orders': [[12, 8], [8, 12]], 'seeds': [93721, 93722],
                'criterion': 'Both 12-core runs must validate all operations and meet the existing 0.99 full-write '
                             'pacing gate, then a 300k pilot is eligible.'}
        plan_path = LAYOUT / 'plan.json'
        self.put(plan_path, json.dumps(plan, indent=2) + '\n')
        rows = []
        for index, (block, shards, seed) in enumerate(((1, 12, 93721), (1, 8, 93721), (2, 8, 93722), (2, 12, 93722))):
            tag = f'pace200-b{block}-n{shards}'
            row = dict(tag=tag, seed=seed, shards=shards, mode='stock', rate=200000, start=2*index, end=2*index+1,
                       schedule=f'schedule-{seed}', clean=index != 0, achieved_fraction=0.99, cpu_error='')
            rows.append(row)
            self.put(CACHE / 'runs' / tag / 'raw.json', json.dumps(row))
        decision = dict(plan=reproduce.digest(self.source / plan_path), rows=rows, passed=False)
        self.put(LAYOUT_DECISION, json.dumps(decision, indent=2) + '\n')

    def replay(self, initial=False):
        with contextlib.redirect_stdout(io.StringIO()):
            reproduce.replay(self.out, initial, self.original_root)

    def test_full_replay_checks_published_outputs_and_preserves_source(self):
        def snapshot():
            return {p: reproduce.digest(p) for p in self.source.rglob('*') if p.is_file()}

        original = snapshot()
        self.replay()
        checked = json.loads((self.out / 'checked.json').read_text())
        stages = {row['step']: row for row in checked}
        expected = {
            'operator-paired': {'cases.csv', 'decision.json'},
            'operator-paired-report': {'operator-paired.pdf', 'operator-held.tex', 'operator-pair-slide.tex'},
            'smt-smoke': {'feasibility.json'},
            'smt-operator': {'cases.csv', 'decision.json'},
            'smt-operator-report': {'smt-paired.pdf', 'smt-held.tex', 'smt-result-slide.tex'},
            'cache-held-results': {'curves.csv', 'decision.json'},
            'cache-layout-probe': {'decision.json'},
            'cache-held-prose': {'cache-extension.tex', 'cache-result-slides.tex'},
            'cache-figures': {'cache-display.json', 'cache-curves.pdf', 'cache-calibration-talk.pdf', 'cache-held.pdf', 'cache-batches.pdf'},
            'cache-async-sender': {'decision.json'},
            **{run.name: {'diagnostic.json', 'peers.json'} for run in RUNS},
        }
        for name, filenames in expected.items():
            row = stages[name]
            self.assertEqual({Path(path).name for path in row['files']}, filenames)
            self.assertEqual(row['log_sha256'], reproduce.digest(self.out / (name + '.log')))
        for name in ('operator-paired', 'smt-operator', 'cache-async-sender'):
            self.assertEqual(stages[name]['argv'][1:], ['replay'])
        self.assertEqual(stages['smt-smoke']['argv'][1:], ['--replay-smt-smoke'])
        for run in RUNS:
            self.assertEqual(stages[run.name]['argv'][1:], [run.name])
        self.assertEqual(stages['cache-layout-probe']['files'],
                         {str(LAYOUT_DECISION): original[self.source / LAYOUT_DECISION]})
        table = stages['cache-held-results']
        self.assertEqual(table['files'][str(TABLE)], original[self.source / TABLE])
        self.assertEqual(table['original_root'], str(self.original_root))
        self.assertEqual(table['relocated_error_file_sha256'][str(TABLE)],
                         reproduce.digest(self.out / 'relocated-errors' / TABLE))
        self.assertEqual(stages['cache-async-sender']['relocated_error_file_sha256'][str(ASYNC)],
                         reproduce.digest(self.out / 'relocated-errors' / ASYNC))
        self.assertEqual(snapshot(), original)
        self.assertEqual(json.loads((self.out / 'complete.json').read_text()), {
            'initial_only': False, 'steps': len(checked), 'files': sum(len(s['files']) for s in checked),
        })
        with self.assertRaises(FileExistsError):
            self.replay()

    def test_initial_only_needs_neither_cache_nor_the_full_plan(self):
        shutil.rmtree(self.source / CACHE)
        (self.source / PLAN).unlink()
        self.replay(initial=True)
        checked = json.loads((self.out / 'checked.json').read_text())
        self.assertEqual([s['step'] for s in checked],
                         ['first-probe', 'epoch', 'ordinary', 'confirmation', 'packet', 'field', 'figures'])
        self.assertFalse((self.out / 'tree' / CACHE).exists())

    def test_changed_raw_fails_the_async_decision(self):
        self.put(RAW, '18\n')
        with self.assertRaisesRegex(ValueError, 'replay differs.*async-sender/decision.json'):
            self.replay()
        self.assertFalse((self.out / 'complete.json').exists())

    def test_missing_raw_fails_the_producer(self):
        (self.source / RAW).unlink()
        with self.assertRaises(subprocess.CalledProcessError):
            self.replay()
        self.assertIn('fixture-input', (self.out / 'cache-async-sender.log').read_text())
        self.assertFalse((self.out / 'complete.json').exists())

    def test_missing_archived_diagnostic_is_still_expected(self):
        shutil.rmtree(self.source / RUN)
        with self.assertRaisesRegex(FileNotFoundError, RUN.name + '/peers.json'):
            self.replay()
        self.assertFalse((self.out / 'complete.json').exists())

    def test_missing_layout_run_fails_replay(self):
        tag = 'pace200-b2-n8'
        shutil.rmtree(self.source / CACHE / 'runs' / tag)
        with self.assertRaises(subprocess.CalledProcessError):
            self.replay()
        self.assertIn(tag + '/raw.json', (self.out / 'cache-layout-probe.log').read_text())
        self.assertFalse((self.out / 'complete.json').exists())

    def test_changed_layout_verdict_fails_replay(self):
        decision = json.loads((self.source / LAYOUT_DECISION).read_text())
        decision['passed'] = True
        self.put(LAYOUT_DECISION, json.dumps(decision, indent=2) + '\n')
        with self.assertRaisesRegex(ValueError, 'replay differs.*layout-probe/decision.json'):
            self.replay()
        self.assertFalse((self.out / 'complete.json').exists())

    def test_layout_probe_rejects_unpaired_schedule_and_out_of_order_epochs(self):
        path = CACHE / 'runs/pace200-b1-n8/raw.json'
        row = json.loads((self.source / path).read_text())
        for changes, error in (({'schedule': 'other'}, 'arrival schedule changed with layout'),
                               ({'start': 0}, 'sender layout probe ran out of order')):
            with self.subTest(error=error):
                self.out = self.source.parent / error
                self.put(path, json.dumps({**row, **changes}))
                with self.assertRaises(subprocess.CalledProcessError):
                    self.replay()
                self.assertIn(error, (self.out / 'cache-layout-probe.log').read_text())
                self.assertFalse((self.out / 'complete.json').exists())

    def test_a_producer_cannot_pass_with_a_stale_fig_copy(self):
        self.put('follow-up/omit-output', str(FIG / 'smt-paired.pdf'))
        with self.assertRaisesRegex(FileNotFoundError, 'tree/follow-up/report/figures/smt-paired.pdf'):
            self.replay()
        self.assertFalse((self.out / 'complete.json').exists())

    def test_symlink_in_input_tree_is_rejected(self):
        (self.source / CACHE / 'linked').symlink_to(self.source / RAW)
        with self.assertRaisesRegex(ValueError, 'symlink in replay input'):
            self.replay()
        self.assertFalse((self.out / 'complete.json').exists())

    def test_missing_file_comparison_preserves_evidence_and_remote_paths(self):
        root = self.out / 'tree'
        def message(path):
            return '[Errno 2] No such file or directory: ' + repr(str(path))

        actual = reproduce.local_error(message(root / RAW), root)
        self.assertEqual(actual, reproduce.local_error(message(self.original_root / RAW), self.original_root))
        self.assertNotEqual(actual, reproduce.local_error(message(self.original_root / RAW.parent / 'other'), self.original_root))
        remote = message(Path('/mnt/cloudlab') / RAW)
        self.assertEqual(reproduce.local_error(remote, root), remote)
        self.assertEqual(reproduce.local_error(remote, self.original_root), remote)

    def test_smt_smoke_fails_when_raw_input_is_missing(self):
        (self.source / SMOKE_RAW).unlink()
        with self.assertRaises(subprocess.CalledProcessError):
            self.replay()
        self.assertIn('exercise.txt', (self.out / 'smt-smoke.log').read_text())
        self.assertFalse((self.out / 'complete.json').exists())

    def test_relocation_rejects_conflicting_duplicate_json_keys(self):
        archived = (self.source / ASYNC).read_text()
        archived = archived.replace('"valid": false', '"valid": true, "valid": false')
        self.put(ASYNC, archived)
        with self.assertRaisesRegex(ValueError, 'duplicate JSON key: valid'):
            self.replay()
        self.assertFalse((self.out / 'complete.json').exists())

    def test_relocation_changes_only_the_designated_member(self):
        def message(root):
            return '[Errno 2] No such file or directory: ' + repr(str(root / RAW))

        archived_name = 'archived.json'
        replayed_name = 'replayed.json'
        actual_root = self.out / 'tree'
        archived = message(self.original_root)
        documents = [
            (archived_name, {'trials': [{'error': archived}], 'outside': {'error': archived}}),
            (replayed_name, {'trials': [{'error': message(actual_root)}], 'outside': {'error': archived}}),
        ]
        for name, document in documents:
            self.put(name, json.dumps(document, indent=2) + '\n')
        archived_path, replayed_path = (self.source / row[0] for row in documents)
        normalize = reproduce.normalized_errors
        base = normalize(archived_path, 'trials.error', self.original_root)
        self.assertEqual(base, normalize(replayed_path, 'trials.error', actual_root))
        documents[1][1]['outside']['error'] = message(actual_root)
        self.put(replayed_name, json.dumps(documents[1][1], indent=2) + '\n')
        self.assertNotEqual(base, normalize(replayed_path, 'trials.error', actual_root))

    def test_relocation_rejects_changed_json_whitespace(self):
        archived = (self.source / ASYNC).read_text()
        self.put(ASYNC, archived.replace('"valid": false', '"valid" : false'))
        with self.assertRaisesRegex(ValueError, 'replay differs.*async-sender/decision.json'):
            self.replay()
        self.assertFalse((self.out / 'complete.json').exists())

    def test_relocation_rejects_changed_csv_line_endings(self):
        archived = (self.source / TABLE).read_bytes()
        self.assertIn(b'\r\n', archived)
        self.put(TABLE, archived.replace(b'\r\n', b'\n').decode())
        with self.assertRaisesRegex(ValueError, 'replay differs.*analysis/curves.csv'):
            self.replay()
        self.assertFalse((self.out / 'complete.json').exists())

    def test_archived_remote_prefix_fails_replay(self):
        archived = (self.source / ASYNC).read_text()
        self.assertIn(str(self.original_root), archived)
        self.put(ASYNC, archived.replace(str(self.original_root), '/mnt/cloudlab'))
        with self.assertRaisesRegex(ValueError, 'replay differs.*async-sender/decision.json'):
            self.replay()
        self.assertFalse((self.out / 'complete.json').exists())


if __name__ == '__main__':
    unittest.main()

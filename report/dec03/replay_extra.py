"""Independently rebuild the echo and whole-core release results in a new offline tree."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
E = Path('artifacts/extension-2026-12-02')
B = E / 'burst'
F = B / 'junction-focus/two-core/absolute-release'
X = E / 'echo-max-private'
PLAN = '054a263450e4c3a0ed09c6f38e6320025f39941b70e51b43e8ee2aa742d00b0c'
sys.path.insert(0, str(ROOT / 'follow-up/report'))
from reproduce import clone_tree


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def unique(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError('duplicate JSON key ' + key)
        obj[key] = value
    return obj


def decoded(path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique)


def replay(out):
    out.mkdir(parents=True, exist_ok=False)
    tree = out / 'tree'
    def copy(path):
        dest = tree / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        if (ROOT / path).is_dir():
            clone_tree(ROOT / path, dest)
        else:
            shutil.copy2(ROOT / path, dest)
    for path in ('benchmark', 'extensions/sharded', 'follow-up', 'report/dec03', E / 'placement.json',
                 E / 'operations/current-placement.json', E / 'operations/host-command.py',
                 E / 'operations/admitted64-stage-observed.json',
                 E / 'sharded/client-stage.json', E / 'sharded/identity-final.json'):
        copy(path)
    for path in sorted((ROOT / B).iterdir()):
        if path.name not in ('remote-archives', '__pycache__'):
            copy(path.relative_to(ROOT))
    ledger = decoded(ROOT / 'report/dec03/echo-studies.json')
    for study in ledger:
        copy(X / Path(study['summary']).parts[0])
    sender_controls = ROOT / 'report/dec03/echo-prefault.json'
    if sender_controls.is_file():
        copy(X / 'prefault-4096-16mib')
        copy(E / 'independent-checks/prefault-physical')
    million_controls=ROOT/'report/dec03/echo-million64.json'
    if million_controls.is_file():
        copy(X/'million-64-16mib')
        copy(E/'operations/million64-stage-observed.json')
    stages = []
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', SOURCE_DATE_EPOCH='1796256000', TZ='UTC')
    def run(name, argv, code=0):
        command = [sys.executable, *map(str, argv)]
        log = out / (name + '.log')
        with log.open('xb') as output:
            result = subprocess.run(command, cwd=tree, env=env, stdout=output, stderr=subprocess.STDOUT)
        if result.returncode != code:
            raise ValueError(f'{name} exited {result.returncode}, expected {code}: {log}')
        stages.append(dict(name=name, argv=command, exit=code, log_sha256=sha(log), outputs={}))
        return log
    def compare(actual, reference, semantic=False):
        ref = ROOT / reference
        if not (decoded(actual) == decoded(ref) if semantic else sha(actual) == sha(ref)):
            raise ValueError('replay differs: ' + str(reference))
        stages[-1]['outputs'][str(reference)] = dict(reference_sha256=sha(ref), produced_sha256=sha(actual),
                                                      comparison='strict-json' if semantic else 'bytes')
    log = run('absolute-primary', ['follow-up/junction/absolute_release.py', 'replay',
                                   '--plan-sha256', PLAN], 1)
    result = decoded(log)
    if result.get('complete_chronology') is not True or result.get('passed') is not False or result.get('plan_sha256') != PLAN:
        raise ValueError('absolute-release evidence is incomplete')
    compare(log, F / 'replay-decision.json', semantic=True)
    alt = out / 'absolute-independent.json'
    run('absolute-independent', [F / 'independent/independent.py', B, F / 'independent/frozen-replay.json', alt])
    compare(alt, F / 'independent/independent-summary.json')
    for study in ledger:
        ref = X / study['summary']
        case_dir = Path(study['summary']).parts[0]
        if case_dir in ('fixed-64', 'refined-4096'):
            dest = out / case_dir
            run(case_dir, ['extensions/sharded/refined_analysis.py', X / case_dir, dest,
                           *(['--fixed-64'] if case_dir == 'fixed-64' else [])])
            compare(dest / 'decision.json', ref)
            compare(dest / 'cells.csv', ref.parent / 'cells.csv')
        else:
            script = 'admitted64.py' if study['size'] == 64 else 'deeper_capacity.py'
            # Only remove outputs inside this fresh copy. Replay must produce the generation afresh.
            shutil.rmtree(tree / X / case_dir / 'replay')
            external = []
            if script == 'admitted64.py':
                pin = decoded(tree / E / 'operations/admitted64-stage-observed.json')['stage_sha256']
                if pin != study['stage_sha256']:
                    raise ValueError('externally retained stage hash differs')
                external = ['--stage-sha256', pin]
            run(case_dir, [Path('extensions/sharded') / script, 'replay', *external])
            compare(tree / ref, ref)
            compare(tree / ref.parent / 'summary.csv', ref.parent / 'summary.csv')
    if sender_controls.is_file():
        pinned = decoded(sender_controls)
        ref = X / 'prefault-4096-16mib/replay' / pinned['sha256'] / 'summary.json'
        if sha(ROOT / ref) != pinned['sha256']:
            raise ValueError('prefault evidence digest differs')
        shutil.rmtree(tree / X / 'prefault-4096-16mib/replay')
        run('prefault-4096', ['extensions/sharded/prefault_capacity.py', 'replay'])
        compare(tree / ref, ref)
    if million_controls.is_file():
        pinned=decoded(million_controls)
        ref=X/'million-64-16mib/replay'/pinned['sha256']/'summary.json'
        if (sha(ROOT/ref)!=pinned['sha256']
              or decoded(tree/E/'operations/million64-stage-observed.json')['stage_sha256']!=pinned['stage_sha256']):
            raise ValueError('million-rate study or external stage hash differs')
        shutil.rmtree(tree/X/'million-64-16mib/replay')
        run('million64',['extensions/sharded/million64.py','replay','--stage-sha256',pinned['stage_sha256']])
        compare(tree/ref,ref)
        compare(tree/ref.parent/'summary.csv',ref.parent/'summary.csv')
    tenant = B / 'junction-focus/tenant-churn'
    generation = tenant / 'jf-cha-held2'
    tenant_pin = '2c7b8d90b2e98f6d0f60cd1ba962fb12c5ab65f69faa9af4f5e1015f11d860e2'
    held = out / 'tenant-held.json'
    run('tenant-held', ['follow-up/junction/tenant_replay.py', generation, 'held',
                        '--plan-sha256', tenant_pin, '--output', held], 1)
    actual = decoded(held)
    ref = generation/'held-portable.json'
    original = Path('/Users/robertjahnke/Desktop/Operating Systems/combining-wait-and-receive-in-junction')
    # The frozen acquisition stopped before this sentinel. Its five diagnostic paths relocate.
    case = 'jf-cha-held2-b4-shared-pulse'
    stopped = next(c for c in actual['cells'] if c['row']['case'] == case)
    failures = stopped['role_failures']['sentinel']
    for key, filename in [('archive_error', 'evidence.tar.gz'), *[(k,k) for k in
                         ('before.json','after.json','after-transfer.json','result.json')]]:
        parent = failures if key=='archive_error' else failures[key]
        field = key if key=='archive_error' else 'error'
        suffix = generation/'held/cells'/case/'sentinel'/filename
        if (tree/suffix).exists() or parent[field] != 'missing/nonregular evidence '+str(tree/suffix):
            raise ValueError('missing sentinel field differs: '+filename)
        parent[field] = 'missing/nonregular evidence '+str(original/suffix)
    if actual != decoded(ROOT/ref):
        raise ValueError('tenant held verdict differs after five exact error-path relocations')
    stages[-1]['outputs'][str(ref)] = dict(reference_sha256=sha(ROOT/ref), produced_sha256=sha(held),
                                          comparison='strict-json after five named absent-sentinel path relocations')
    second = decoded(tree / tenant / 'independent/held-2-verdict.json')
    same = lambda obj: {k:v for k,v in obj.items() if k!='reducer_sha256'}
    if same(second) != same(actual):
        raise ValueError('independent tenant adjudication differs')
    bootstrap = decoded(ROOT/'report/dec03/bootstrap-study.json')
    generation = B/'junction-focus/bootstrap-alternative'/bootstrap['stamp']
    def relocate_bootstrap_errors(obj,primary):
        # The compressor supervisor exited before the sentinel and final scheduler snapshot.
        cell=obj['cells'][23]
        assert cell['row']['case']=='jf-cha-aff1-b4-shared4-pulse' and cell.get('operational_gate') is not True
        folder=generation/'held/cells'/cell['row']['case']
        def move(container,key,suffix,prefix=''):
            message=prefix+'missing/nonregular evidence '
            assert not (tree/folder/suffix).exists() and container[key]==message+str(tree/folder/suffix)
            container[key]=message+str(original/folder/suffix)
        sentinel=cell['role_failures']['sentinel']
        move(sentinel,'archive_error','sentinel/evidence.tar.gz')
        for filename in ('before.json','after.json','after-transfer.json','result.json'):
            move(sentinel[filename],'error','sentinel/'+filename)
        if primary:
            move(cell['errors'],2,'ias-after.json','scheduler: ValueError: ')
    for stage_name in (['pilot','held'] if bootstrap['stage']=='held' else ['pilot']):
        is_pilot=stage_name=='pilot'
        pin=sha(tree/generation/(stage_name+'-plan.json'))
        source_name='independent_bootstrap.py' if is_pilot else 'independent_bootstrap_held.py'
        reference = generation/('pilot-replay.json' if is_pilot else bootstrap['primary'])
        other = generation/('pilot-independent.json' if is_pilot else bootstrap['second'])
        saved_primary, saved_secondary=decoded(ROOT/reference),decoded(ROOT/other)
        if pin!=saved_primary['plan_sha256'] or pin!=saved_secondary['plan_sha256']:
            raise ValueError('bootstrap source decisions carry different plan hashes')
        flags=['--held-plan-sha256',sha(tree/generation/'held-plan.json')] if is_pilot else []
        out_primary=out/('bootstrap-'+stage_name+'-primary.json')
        run('bootstrap-'+stage_name+'-primary',['follow-up/junction/bootstrap_replay.py',generation,stage_name,
            '--plan-sha256',pin,*flags,'--output',out_primary],int(not saved_primary['passed']))
        if is_pilot or saved_primary['acquisition_closed']:
            compare(out_primary,reference)
        else:
            check=decoded(out_primary)
            relocate_bootstrap_errors(check,True)
            if check!=saved_primary:
                raise ValueError('held bootstrap replay differs after exact failed-cell relocation')
            stages[-1]['outputs'][str(reference)]=dict(reference_sha256=sha(ROOT/reference),
                produced_sha256=sha(out_primary),comparison='strict JSON after six archived absent-file path relocations')
        source = ROOT/E/'independent-checks/bootstrap-integration'/source_name
        if sha(source)!=saved_secondary['reducer_sha256']:
            raise ValueError('wrong independently reviewed reducer source')
        scratch=out/('alternate-'+stage_name)
        scratch.mkdir()
        source_text=source.read_text()
        old_setting="ROOT = Path('/Users/robertjahnke/Desktop/Operating Systems/combining-wait-and-receive-in-junction')"
        if source_text.count(old_setting)!=1:
            raise ValueError('independent reducer relocation anchor differs')
        relocated=scratch/source_name
        relocated.write_text(source_text.replace(old_setting,'ROOT = Path('+repr(str(tree))+')'))
        out_secondary=scratch/'report.json'
        run('bootstrap-'+stage_name+'-independent',[relocated,generation,stage_name,'--plan-sha256',pin,
            '--output',out_secondary],int(not saved_secondary['passed']))
        observed=decoded(out_secondary)
        if not is_pilot and not saved_primary['acquisition_closed']:
            relocate_bootstrap_errors(observed,False)
        if observed['reducer_sha256']!=sha(relocated):
            raise ValueError('independent reducer execution hash differs')
        observed['reducer_sha256']=sha(source)
        if observed!=saved_secondary:
            raise ValueError('independent raw replay differs after source-path relocation')
        stages[-1]['outputs'][str(other)]=dict(reference_sha256=sha(ROOT/other),produced_sha256=sha(out_secondary),
            comparison='strict JSON after changing the one root assignment and verifying both reducer hashes')
    for name, figures, tex in [('absolute_text', ['absolute-work-window.pdf'], ['absolute-result-slide.tex']),
                               ('bootstrap_text', ['bootstrap-display.json','bootstrap-affinity.pdf'], ['bootstrap-result-slide.tex']),
                               ('tenant_text', ['tenant-joins.pdf','tenant-joins.json'], ['tenant-result-slide.tex']),
                               ('echo_text', ['echo-capacity-rungs.pdf','echo-display.json'],
                                ['echo-result-slides.tex','echo-extension.tex'])]:
        outputs = [Path('follow-up/report/figures') / f for f in figures] + [Path('report/dec03') / f for f in tex]
        if name == 'absolute_text':
            outputs.append(Path('follow-up/report/absolute-held.tex'))
        if name == 'bootstrap_text':
            outputs.append(Path('follow-up/report/bootstrap-held.tex'))
        if name == 'tenant_text':
            outputs.append(Path('follow-up/report/tenant-held.tex'))
        if name == 'echo_text' and sender_controls.is_file():
            outputs.extend([Path('follow-up/report/figures/echo-sender-first-touch.pdf'),
                            Path('report/dec03/echo-sender-slide.tex')])
        for output in outputs:
            (tree / output).unlink()
        run(name, [Path('follow-up/report') / (name + '.py')])
        for output in outputs:
            compare(tree / output, output)
    (out / 'complete.json').write_text(json.dumps(stages, indent=2) + '\n')
    print('Checked', len(stages), 'stages and', sum(len(s['outputs']) for s in stages), 'outputs')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('out', type=Path)
    replay(parser.parse_args().out.resolve())

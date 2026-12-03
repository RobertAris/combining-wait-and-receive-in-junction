"""Bind two operational replays of the closed bootstrap pilot to its prospective plans."""
import argparse
import hashlib
import json
from pathlib import Path
import time

METHOD = 'bootstrap-alternative-operational-v1'


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def publish(path, contents):
    if path.exists():
        if path.read_bytes() != contents:
            raise ValueError('existing receipt differs: ' + str(path))
    else:
        with path.open('xb') as handle:
            handle.write(contents)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('directory','stage_receipt','primary','secondary'):
        parser.add_argument(name,type=Path)
    args = parser.parse_args()
    stage = args.directory.resolve()
    seal = read(args.stage_receipt)
    files = {'seal_sha256':'stage-seal.json','pilot_plan_sha256':'pilot-plan.json',
             'held_plan_sha256':'held-plan.json','deployment_sha256':'deployment.json'}
    if any(sha(stage / name) != seal[key] for key,name in files.items()):
        raise ValueError('current pilot inputs differ from the external stage witness')
    manifest = stage/'pilot-manifest.json'
    final = read(manifest)
    plan = read(stage/'pilot-plan.json')
    expected = dict(study='bootstrap-alternative',method=METHOD,stage='pilot',stamp=plan['stamp'],
                    deployment_sha256=seal['deployment_sha256'],plan_sha256=seal['pilot_plan_sha256'],
                    held_plan_sha256=seal['held_plan_sha256'],seal_sha256=seal['seal_sha256'],
                    manifest_sha256=sha(manifest))
    reducers = []
    for path in (args.primary,args.secondary):
        result=read(path)
        if (any(result[k] != v for k,v in expected.items()) or result['passed'] is not True
                or result['operational_gates_passed'] is not True or result['integrity_errors']
                or result['manifest_error'] is not None or len(result['cells']) != 7
                or [c['row'] for c in result['cells']] != plan['rows']
                or any(c.get('operational_gate') is not True for c in result['cells'])):
            raise ValueError('operational replay failed: '+str(path))
        reducers.append(result['reducer_sha256'])
    if len(set(reducers)) != 2 or final['complete'] is not True or final['error'] is not None:
        raise ValueError('two independent passing reducers on a complete pilot are required')
    now=time.time_ns()
    if now <= final['finished_ns'] or (stage/'held').exists():
        raise ValueError('admission must follow pilot closure and precede held work')
    receipt=dict(schema=1,study=expected['study'],method=METHOD,passed=True,admitted_ns=now,
                 pilot_plan_sha256=expected['plan_sha256'],held_plan_sha256=expected['held_plan_sha256'],
                 pilot_manifest_sha256=expected['manifest_sha256'],seal_sha256=expected['seal_sha256'],
                 pilot_replay_sha256=sha(args.primary))
    publish(stage/'pilot-replay.json',args.primary.read_bytes())
    publish(stage/'pilot-independent.json',args.secondary.read_bytes())
    publish(stage/'pilot-admission.json',(json.dumps(receipt,indent=2,sort_keys=True)+'\n').encode())
    print(json.dumps(receipt,sort_keys=True))


if __name__ == '__main__':
    main()

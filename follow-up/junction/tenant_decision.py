"""Issue a prospective pilot admission only after the two source-bound off-host replays agree."""
import argparse
import json
from pathlib import Path
import time

import tenant_replay
import tenant_study as study


def admit(stage, independent_path, verifier_sha, held_sha):
    deps = study.dependencies()
    deployment = study.read(stage/'deployment.json')
    pilot = study.read(stage/'pilot-plan.json')
    manifest_path = stage/'pilot-manifest.json'
    manifest = study.read(manifest_path)
    pilot_sha = study.digest(stage/'pilot-plan.json')
    frozen_held = study.digest(stage/'held-plan.json')
    study.need(held_sha == frozen_held, 'wrong external held plan hash')
    study.check_plan(pilot, 'pilot', deployment, study.digest(stage/'deployment.json'), study.schedules_for(deps))
    study.verify_pilot_manifest(deps, stage, pilot, pilot_sha, manifest)
    earlier = study.read(independent_path)
    study.need(earlier['reducer_sha256'] == verifier_sha, 'independent verifier hash differs')
    actual = tenant_replay.replay(stage, 'pilot', pilot_sha)
    def evidence_bytes(outcome):
        fields = {k:v for k,v in outcome.items() if k!='reducer_sha256'}
        return json.dumps(fields, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    study.need(evidence_bytes(actual) == evidence_bytes(earlier), 'independent and portable replays differ')
    study.need(actual['operational_gates_passed'] is True and actual['passed'] is True
               and actual['manifest_sha256'] == study.digest(manifest_path), 'operational admission failed')
    evidence = dict(independent_sha256=study.digest(independent_path), independent_reducer_sha256=verifier_sha,
                    portable_reducer_sha256=actual['reducer_sha256'], pilot_manifest_sha256=study.digest(manifest_path))
    token = dict(schema=1, passed=True, pilot_plan_sha256=pilot_sha, pilot_manifest_sha256=evidence['pilot_manifest_sha256'],
                 held_plan_sha256=held_sha, admitted_ns=time.time_ns())
    study.check_admission(token, pilot_sha, evidence['pilot_manifest_sha256'], held_sha, manifest['finished_ns'], time.time_ns())
    study.save(stage/'independent-agreement.json', evidence)
    study.save(stage/'pilot-admission.json', token)
    print('Admitted', deployment['stamps']['held'], 'plan', held_sha)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', type=Path)
    parser.add_argument('independent', type=Path)
    parser.add_argument('--verifier-sha256', required=True)
    parser.add_argument('--held-sha256', required=True)
    args = parser.parse_args()
    admit(args.stage.resolve(), args.independent.resolve(), args.verifier_sha256, args.held_sha256)

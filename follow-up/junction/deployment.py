"""Seal prospective roles and verify a direct Junction held comparison from raw receipts."""
import argparse
import csv
import hashlib
import json
import tempfile
import time
from pathlib import Path

from comparisons import cells_for, freeze, treatment
from configs import HERE, MODES, OUT, expected, raw
from held_custody import check
from paired import decision
from pacing import first_writes
from study import analyze, verified_guest
from capacity_trial import schedule
from remote_trial import sha


def validate_shared(stock,candidate,evidence):
    if candidate['mode']!='shared':return
    from configs import SHARE_SPEC, share_spec
    spec=share_spec()
    if (stock!=treatment(spec['base_mode'],spec['be_delay']) or candidate!=treatment('shared',spec['be_delay'])
            or spec['label']!=stock['label'] or evidence.get(SHARE_SPEC.name)!=sha(SHARE_SPEC)):
        raise ValueError('shared treatment must match the sealed stock settings, CPUs and software')

def seal(name, stock, candidate, records, rationale):
    if stock==candidate or not rationale.strip():
        raise ValueError('distinct stock and candidate, with recorded reason, required')
    hashes={str(f.relative_to(OUT)):sha(f) for f in records}
    validate_shared(stock,candidate,hashes)
    if not hashes:raise ValueError('selection lacks calibration/diagnostic evidence')
    path=freeze(name,cells_for([stock,candidate],list(range(1,11)),4000,held=True),stock['label'],'held')
    data=dict(stage='held',stock=stock,candidate=candidate,rate=4000,threshold=0.10,
              plan_sha256=sha(path),rationale=rationale,
              evidence=hashes)
    lock=OUT/'plans'/(name+'-selection.json')
    if lock.exists():
        previous=json.loads(lock.read_text())
        if {k:v for k,v in previous.items() if k!='sealed_unix_ns'}!=data:
            raise ValueError('held selection already frozen with different inputs')
        return path
    data['sealed_unix_ns']=time.time_ns()
    with lock.open('x') as f:json.dump(data,f,indent=2);f.write('\n')
    return path


def check_lock(path):
    plan=json.loads(path.read_text())
    lock=json.loads(path.with_name(path.stem+'-selection.json').read_text())
    stock,candidate=lock['stock'],lock['candidate']
    if (path!=OUT/'plans'/(plan['name']+'.json') or plan['stage']!='held' or lock['stage']!='held'
            or lock['plan_sha256']!=sha(path) or lock['threshold']!=.10 or lock['rate']!=4000
            or plan['reference']!=stock['label'] or stock['label']==candidate['label']
            or plan['cells']!=cells_for([stock,candidate],list(range(1,11)),4000,held=True)
            or not lock['evidence']):
        raise ValueError('held plan differs from its prospective selection')
    validate_shared(stock,candidate,lock['evidence'])
    for rel,digest in lock['evidence'].items():
        p=(OUT/rel).resolve()
        if not p.is_relative_to(OUT.resolve()) or sha(p)!=digest:raise ValueError('selection input drift: '+rel)
    return plan,lock


def verified_decision(path, output):
    plan,lock=check_lock(path)
    name=plan['name'];stock=lock['stock']['label'];cand=lock['candidate']['label']
    evidence=dict(positive=False,plan_sha256=sha(path),selection_sha256=sha(path.with_name(name+'-selection.json')),
                  baseline=stock,candidate=cand,stage='held',unavailable=[],trials=[])
    for cell in plan['cells']:
        for co in (False,True):
            tag=f"jf-{name}-b{cell['block']}-{cell['label']}-"+('co' if co else 'alone')
            d=raw/'capacity'/tag
            record=dict(case=tag,block=cell['block'],label=cell['label'],co=co)
            for file in ('trial.json','group-result.json','counts.json','analysis.json','0.csv','0.tsv'):
                if (d/file).is_file():record[file]=sha(d/file)
                else:record.setdefault('missing',[]).append(file)
            if (d/'analysis.json').exists():
                v=json.loads((d/'analysis.json').read_text())
                record['endpoints']=v.get('services');record['reasons']=v.get('degradation_reasons')
            evidence['trials'].append(record)
            if record.get('missing'):
                evidence['unavailable'].append(dict(case=tag,reason='missing raw files',files=record['missing']))
    try:
        if evidence['unavailable']:raise ValueError('incomplete physical trials')
        custody=check(plan,stock,cand,raw/'capacity')
        with tempfile.TemporaryDirectory() as scratch:
            tmp=Path(scratch)
            for i in range(1,11):
                target=tmp/f'b{i}.tsv';schedule(target,4000,24,0,1,'sync',78100+i)
                h=sha(target)
                if any(v['schedule_sha256']!=h for v in custody.values() if v['block']==i):
                    raise ValueError('held schedule differs from frozen seeded generator')
            for v in evidence['trials']:
                case=v['case'];d=raw/'capacity'/case
                group=json.loads((d/'group-result.json').read_text())
                if group['start_wall_ns']<=lock['sealed_unix_ns']:
                    raise ValueError('client group started before the selection was sealed')
                if any((d/p).exists() for p in ('ias-before.json','runtime-before.json')) or (OUT/'traces'/case).exists():
                    raise ValueError('instrumentation present in held performance window')
            rows=analyze(OUT/(name+'-cells.json'),tmp/'verified.csv',stock)
        by_id={r['case']:r for r in rows}
        if set(by_id)!=set(custody) or len(rows)!=40:raise ValueError('manifest misses or duplicates a planned trial')
        stats=[]
        for b in range(1,11):
            den_name=f'jf-{name}-b{b}-{stock}-ded'
            denominator=verified_guest(den_name,expected(MODES[lock['stock']['mode']][0]))
            for role,label in (('baseline',stock),('candidate',cand)):
                token=f'jf-{name}-b{b}-{label}'
                co,alone=(by_id[token+s] for s in ('-co','-alone'))
                proto=lock['stock'] if role=='baseline' else lock['candidate']
                for r in (co,alone):
                    if any(r[k]!=v for k,v in [('mode',proto['mode']),('be_delay',proto['be_delay']),
                             ('output','file'),('plan_sha256',evidence['plan_sha256']),('stage','held'),
                             ('block',b),('rate',4000),('seed',78100+b),('treatment',label),('ded',token+'-ded')]):
                        raise ValueError('measurement record differs from the frozen profile')
                worker=verified_guest(co['case'],expected(MODES[co['mode']][0]))
                rates=first_writes(raw/'capacity'/co['case'],raw/'capacity'/alone['case'],worker)
                for r,m in zip((co,alone),rates,strict=True):
                    saved=custody[r['case']]
                    if abs(saved['first_write_pacing']-m['full_write'])>1e-10:raise ValueError('raw first writes disagree')
                    if abs(r['pacing']-m['full_release'])>1e-10 or abs(r['subset_pacing']-m['overlap_release'])>1e-10:
                        raise ValueError('raw first attempts disagree')
                    r['full_write']=m['full_write'];r['overlap_write']=m['overlap_write']
                c=custody[co['case']]
                verified=all(r['fixed_gate'] and r['full_write']>=.99 and r['overlap_write']>=.99
                             for r in (co,alone))
                if (co['worker_mib_s']!=worker['host_mib_s'] or co['common_dedicated_mib_s']!=denominator['host_mib_s']
                        or c['role']!=role):raise ValueError('reference or outcome mismatch')
                stats.append(dict(block=b,role=role,order=c['order'],seed=78100+b,expected_rps=4000,
                                  schedule_sha256=c['schedule_sha256'],verified=verified,
                                  work_mib_s=worker['host_mib_s'],common_ref_mib_s=denominator['host_mib_s'],
                                  worker_archive_sha256=worker['archive_sha256'],reference_archive_sha256=denominator['archive_sha256'],
                                  failed=co['failed'],first_us=co['first_p99_us'],whole_us=co['all_p99_us'],
                                  achieved=co['achieved_rps'],pacing=min(co['pacing'],co['full_write']),
                                  subset_failed=co['subset_failed'],subset_first_us=co['subset_first_p99_us'],
                                  subset_whole_us=co['subset_all_p99_us'],subset_achieved=co['subset_rps'],
                                  subset_pacing=min(co['subset_pacing'],co['overlap_write'])))
        evidence['measurements']=stats
        evidence['inference']=decision(stats);evidence['positive']=evidence['inference']['positive']
    except (ValueError,KeyError,FileNotFoundError) as exc:
        evidence['unavailable'].append(dict(reason=str(exc)))
    output.write_text(json.dumps(evidence,indent=2,allow_nan=False)+'\n')
    return evidence


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('plan',type=Path);p.add_argument('output',type=Path)
    a=p.parse_args();result=verified_decision(a.plan.resolve(),a.output)
    print('held pairs:',len(result.get('inference',{}).get('pairs',[])),'positive:',result['positive'],
          'unavailable:',result['unavailable'])

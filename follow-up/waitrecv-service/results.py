"""Recompute paired cache capacity and diagnostic coverage from closed, uninstrumented epochs."""
import argparse
import csv
import json
from pathlib import Path
from physical import OUTPUT,INSTALL,ROOT,raw,sha,validate_epoch,checked_manifest
from metrics import analyze
from experiment import ARMS,HELD_SEEDS

def score(tag):
    d=OUTPUT/'runs'/tag;l=json.loads((d/'launch.json').read_text());mode=l['mode']
    p=OUTPUT/'schedules'/f"r{l['rate']}-s{l['seed']}-n{l['shards']}"
    checked_manifest(p,l['rate'],l['seed'],l['shards'])
    cfg=validate_epoch(raw/'services'/tag,mode)
    g=json.loads((d/'client/group.json').read_text())
    r=analyze(p,d/'client')
    if r['binary_sha256']!=cfg['client_elf'] or l['plan_sha256']!=r['plan_sha256'] or g['diagnostic']!=(mode=='diagnostic'):
        raise ValueError('client or epoch provenance')
    end=json.loads((raw/'services'/tag/'controller-end.json').read_text())
    if end['exit']!=0 or end['issues'] or end['error'] or not end['ready']:raise ValueError('incomplete control epoch')
    cpu_fields=dict(service_cores=None,poll_cores=None,control_cores=None,server_cores=None,cpu_covered_seconds=None,cpu_error='')
    try:
        from cpu_accounting import reduce as cpu_reduce
        cpu=cpu_reduce(d)
        if cpu!=json.loads((d/'server-cpu.json').read_text()) or cpu['usr_mode']!=mode:raise ValueError('CPU replay mismatch')
        roles=cpu['cpu_fraction']
        cpu_fields.update(service_cores=roles['foreground'],poll_cores=roles['ias_poll'],control_cores=roles['ias_control'],
                          server_cores=roles['total'],cpu_covered_seconds=cpu['covered_seconds'])
    except (ValueError,KeyError,OSError) as exc:
        cpu_fields['cpu_error']=str(exc)
    clean=bool(g.get('complete') and all(v.get('exit')==0 for v in g['shards']) and r['ordinary_physical'] and r['fixed_shape'] and r['write_within_20us']>=.99 and r['external_ok'] and not r['failure_count'] and r['total_scheduled']==r['total_validated'])
    return dict(tag=tag,mode=mode,rate=l['rate'],seed=l['seed'],shards=l['shards'],scheduled_ops=r['measured_scheduled'],
                achieved=r['achieved_ops_s'],offered=r['realized_offered_ops_s'],achieved_fraction=r['achieved_fraction'],
                p99_us=r['latency_us'].get('0.99'),get_p99_us=r['get_latency_us'].get('0.99'),set_p99_us=r['set_latency_us'].get('0.99'),
                pacing=r['write_within_20us'],write_p99_us=r['write_lag_us'].get('0.99'),errors=r['errors'],timeouts=r['timeouts'],
                external_ok=r['external_ok'],qualifies=r['qualifies'],clean=clean,start=g['started'],end=g['ended'],schedule=r['schedule_sha256'],
                dispatched_local_ns=l['dispatched_local_ns'],held_plan_sha256=l['held_plan_sha256'],server_sha=cfg['server_elf'],client_sha=cfg['client_elf'],evidence=sha(d/'client/group.json'),**cpu_fields)

def analyze_all():
    plan=json.loads((OUTPUT/'held-plan.json').read_text());by={};rows=[];unavailable=[]
    for d in sorted((OUTPUT/'runs').glob('usr-*')):
        if '-diagnostic-' in d.name:continue
        try:v=score(d.name)
        except (OSError,KeyError,ValueError) as exc:unavailable.append(dict(tag=d.name,reason=str(exc)));continue
        stage=d.name.split('-')[1];v['stage']=stage;rows.append(v)
        if stage in ('held','cal','head') and v['shards']!=plan['headroom_shards' if stage=='head' else 'shards']:
            raise ValueError('observed sender layout differs from frozen study')
        key=(stage,v['seed'],v['rate'],v['mode'])
        if key in by:raise ValueError('duplicate study arm')
        by[key]=v
    gate=plan['material_gain'];contrasts=[];headroom=[]
    for rate in plan['headroom_rates']:
        for mode in ARMS:
            a=by.get(('cal',plan['calibration_seed'],rate,mode));b=by.get(('head',plan['calibration_seed'],rate,mode))
            ok=bool(a and b and a['schedule']==b['schedule'] and a['clean'] and b['clean'] and a['qualifies']==b['qualifies'] and (a['p99_us']<=200)==(b['p99_us']<=200) and a['achieved']>0 and abs(b['achieved']/a['achieved']-1)<=.03)
            headroom.append(dict(rate=rate,mode=mode,passed=ok))
    for bi,seed in enumerate(HELD_SEEDS):
        grouped={m:[] for m in ARMS};paired=True
        for rate in plan['loads']:
            a=by.get(('held',seed,rate,'stock'));b=by.get(('held',seed,rate,'native'))
            if not a or not b:paired=False;continue
            if a['schedule']!=b['schedule'] or min(a['dispatched_local_ns'],b['dispatched_local_ns'])/1e9<=plan['sealed_unix'] or any(z['held_plan_sha256']!=sha(OUTPUT/'held-plan.json') for z in (a,b)) or (a['end']<b['start'] if bi%2 else b['end']<a['start']) is not True:
                raise ValueError('held order, sealing time or workload differs')
            for x in (a,b):grouped[x['mode']].append(x)
        native=[x for x in grouped['native'] if x['qualifies']]
        passes=[x for x in grouped['stock'] if x['qualifies']]
        floor=max((x['rate'] for x in passes),default=0)
        failures=[x for x in grouped['stock'] if x['rate']>floor and x['clean'] and not x['qualifies'] and x['p99_us']>200]
        upper=min((x['offered'] for x in failures),default=None) if passes else None
        achieved=max((x['achieved'] for x in native),default=None)
        bound=achieved/upper if paired and upper and achieved else None
        contrasts.append(dict(seed=seed,paired=paired,highest_stock_passing_rate=floor,native_achieved=achieved,stock_clean_failing_offered=upper,
                              capacity_ratio_lower=bound,passes=bool(bound and bound>=1+gate)))
    folder=OUTPUT/'analysis';folder.mkdir(exist_ok=True)
    if rows:
        with (folder/'curves.csv').open('w',newline='') as f:
            w=csv.DictWriter(f,fieldnames=rows[0]);w.writeheader();w.writerows(rows)
    result=dict(material_gain=gate,positive=all(x['passed'] for x in headroom) and all(x['passes'] for x in contrasts),
                headroom=headroom,blocks=contrasts,unavailable=unavailable,seal_sha256=sha(OUTPUT/'held-plan.json'))
    (folder/'decision.json').write_text(json.dumps(result,indent=2,allow_nan=False)+'\n')
    return rows,result
if __name__=='__main__':
    _,v=analyze_all();print(json.dumps(v,indent=2))

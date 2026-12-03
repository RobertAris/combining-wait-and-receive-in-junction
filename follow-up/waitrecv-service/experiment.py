"""Freeze the paired load grid from calibration and execute both receive modes."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import statistics
import time
from physical import OUTPUT,INSTALL,ROOT,sha,trial,write
from metrics import analyze
from vm_build import OUTPUT as M

LEVELS=(10000,25000,50000,100000,200000)
ARMS=('stock','native')
CAL_SEED=89401
HELD_SEEDS=(92051,92052,92053,92054,92055)
def run_pair(stage,rate,seed,nsh,first_stock,prior=True):
    results={}
    for mode in (ARMS if first_stock else ARMS[::-1]):
        tag=f'usr-{stage}-r{rate}-s{seed}-n{nsh}-{mode}'
        score=OUTPUT/'runs'/tag/'score.json'
        if score.exists() and prior:
            if stage=='held' and json.loads((score.parent/'launch.json').read_text())['held_plan_sha256']!=sha(OUTPUT/'held-plan.json'):
                raise ValueError('resumed pair belongs to a different held selection')
            results[mode]=json.loads(score.read_text())
        else:
            results[mode]=trial(tag,mode,rate,seed,nsh)
    return results

def evidence(rows):
    return [(k,v['achieved_ops_s'],v['latency_us']['0.99'],v['write_within_20us'],v['qualifies']) for k,v in rows.items() if 'latency_us' in v]
def cal():
    rows={}
    for i,rate in enumerate(LEVELS):
        rows[rate]=run_pair('cal',rate,CAL_SEED,8,i%2==0)
        print('calibrated',rate,evidence(rows[rate]),flush=True)
    def complete(pair):
        return set(pair)==set(ARMS) and all('achieved_ops_s' in x and x.get('ordinary_physical') and x.get('fixed_shape') for x in pair.values())
    if any(not complete(x) for x in rows.values()):
        raise RuntimeError('calibration lacks a complete client acquisition at a requested rate')
    def brackets(arm):
        good=sorted(r for r,x in rows.items() if x[arm].get('qualifies'))
        if not good:return (0,min(rows))
        lo=good[-1];hi=min((r for r in rows if r>lo),default=0)
        return lo,hi
    # Up to eight prospective geometric bisections including below the lightest point.
    # Every chosen rate is tested on both modes using the same calibration seed.
    for i in range(8):
        options=[]
        for mode in ARMS:
            lo,hi=brackets(mode)
            if lo==0:
                if hi>=2500:options.append(hi//2)
            elif hi==0:
                if lo<400000:options.append(2*lo)
            elif hi/lo>1.075:options.append(int(round(math.sqrt(lo*hi)/100))*100)
        fresh=[r for r in dict.fromkeys(options) if r not in rows]
        if not fresh:break
        for rate in fresh:
            rows[rate]=run_pair('cal',rate,CAL_SEED,8,i%2==0)
            if not complete(rows[rate]):raise ValueError('missing measured calibration arm at '+str(rate))
    boundary=sorted(set(r for m in ARMS for r in brackets(m) if r))
    if not boundary:raise ValueError('no calibration boundary')
    # Pacing failure can make the upper bound a generator ceiling; evaluate at the
    # stock and native boundaries with another layout before the held plan is sealed.
    if len(boundary)==1:
        extras=sorted(r for r in rows if r>boundary[0])
        if extras:boundary.append(extras[0])
    head_rates=list(boundary)
    for i,rate in enumerate(head_rates):
        alt=run_pair('head',rate,CAL_SEED,12,i%2==0)
        if not complete(alt):raise ValueError('incomplete alternate-layout acquisition')
        print('alternate layout',rate,evidence(alt),flush=True)
    data=dict(sealed_unix=time.time(),loads=boundary,seeds=HELD_SEEDS,shards=8,headroom_shards=12,headroom_rates=head_rates,
              first='native' if 92047&1 else 'stock',material_gain=.10,calibration_seed=CAL_SEED,
              brackets={m:brackets(m) for m in ARMS},inputs={},installation=sha(INSTALL/'installed.json'))
    for s in sorted((OUTPUT/'runs').glob('usr-*/score.json')):
        if '-cal-' in str(s.parent.name) or '-head-' in str(s.parent.name):data['inputs'][s.parent.name]=sha(s)
    dest=OUTPUT/'held-plan.json'
    if dest.exists():
        previous=json.loads(dest.read_text());data['sealed_unix']=previous['sealed_unix']
    write(dest,data)
    return data
def held():
    p=OUTPUT/'held-plan.json';plan=json.loads(p.read_text())
    if tuple(plan['seeds'])!=HELD_SEEDS or plan['first']!='native' or plan['installation']!=sha(INSTALL/'installed.json') or plan['material_gain']!=.10:
        raise ValueError('held plan identity differs')
    for name,h in plan['inputs'].items():
        if sha(OUTPUT/'runs'/name/'score.json')!=h:raise ValueError('calibration changed')
    for b,seed in enumerate(HELD_SEEDS):
        rate_order=plan['loads'][b%len(plan['loads']):]+plan['loads'][:b%len(plan['loads'])]
        if b%2:rate_order=rate_order[::-1]
        for rate in rate_order:run_pair('held',rate,seed,8,b%2==1)
    print('all sealed pairs acquired',flush=True)

def diagnose():
    plan=json.loads((OUTPUT/'held-plan.json').read_text())
    rates=sorted({min(plan['loads']),max(plan['loads']),100000})
    for r in rates:
        tag=f'usr-diagnostic-r{r}-s90571'
        trial(tag,'diagnostic',r,90571,8)
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('stage',choices=('first','cal','held','diagnose'));a=p.parse_args()
    {'first':lambda:run_pair('cal',LEVELS[0],CAL_SEED,8,True),'cal':cal,'held':held,'diagnose':diagnose}[a.stage]()

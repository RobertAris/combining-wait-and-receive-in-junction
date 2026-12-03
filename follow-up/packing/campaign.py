"""Four versus three foreground reservations with a verified batch worker on the released CPU."""
import argparse
import contextlib
import csv
import itertools
import json
import math
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'burst'))
from remote_trial import server,raw,repo,svcroot,service,check_live,put,sha,dump,get
from capacity_trial import case
from capacity_campaign import go,summarize
from compare_capacity import reduce_trial,read
from stack_period import period,policy
from stage_secondary import derive
from summary_tables import scheduler_proof,table
from make_host import generate
PORTS=list(range(44711,44715));ROLES=['four','three','threebatch']
RATES=[4000,8000,16000,32000,64000,96000,128000]

def cpus(role,b):
    original=[4,5,6,7]
    if role!='four':original=[5,6,7,5+(b-1)%3]
    shift=(b-1)%4
    return original[shift:]+original[:shift]
def stage():
    src=raw/'generated/host_policy.py';dst=raw/'generated/host_packed.py'
    derive(dst,lambda p:generate(src,p))
    put(server,dst,svcroot+'/host_packed.py');observed=get(server,['sha256sum',svcroot+'/host_packed.py']).split()[0]
    if observed!=sha(dst):raise ValueError('placement supervisor deployment')
    dump(raw/'generated/host_packed-receipt.json',dict(source=sha(src),derivative=sha(dst),observed=observed))
@contextlib.contextmanager
def receivers(role,b,name,freeze,app):
    cp=cpus(role,b);ep=name+'-'+str(time.time_ns())[-9:]
    with period('linux'),policy(freeze['moderation'],freeze['busy'],lifetime=1740),contextlib.ExitStack() as stack:
        if app=='memcached':
            epochs=[stack.enter_context(service('linux',f'{ep}-i{i}',p,seconds=1650,cpu=c,linux_scheduler='packed')) for i,(p,c) in enumerate(zip(PORTS,cp,strict=True))]
        else:
            from redis_adapter import receiver
            epochs=[stack.enter_context(receiver(p,f'{ep}-i{i}',c,1)) for i,(p,c) in enumerate(zip(PORTS,cp,strict=True))]
        yield epochs
def one(name,role,b,seed,total,phase,epochs,seconds,app):
    placement=cpus(role,b);tag='shared' if role=='threebatch' else 'isolated';d=raw/'capacity'/name
    if not d.exists():
        case(name,tag,PORTS,total//4,phase,seed,seconds,epochs=epochs,group_program='client_group.py' if app=='memcached' else 'redis_group.py')
    prov=read(d/'provenance.json');m=read(d/'trial.json')
    if (m['seed']!=seed or m['rate']!=total//4 or m['phase']!=phase or m['role']!=tag or not m.get('finished')
        or prov['background_cpu']!=4 or [x['port'] for x in prov['services']]!=PORTS):
        raise ValueError('packing identity')
    for i,e in enumerate(prov['services']):
        p=raw/e['epoch']/'verified-server.json';j=read(p)
        if (sha(p)!=e['receipt_sha256'] or j['pid']!=e['pid'] or j['threads']!=1):raise ValueError('packing epoch')
        if app=='memcached':
            if j['target_scheduling']!=dict(policy=0,priority=0,cpus=[placement[i]]) or j['foreground_policy']!='other':raise ValueError('packing service CPU')
        elif j['cpu']!=placement[i]:raise ValueError('Redis placement')
    q=summarize(d)
    print(name,q['pass_all'],flush=True)
    return dict(case=name,config=role,phase=phase,block=b,total=total,app=app,cpus=placement)
def run(stage_name,app='memcached',selected=None):
    check_live();f=read(raw/'freeze.json');out=raw/'packing';out.mkdir(exist_ok=True)
    ab='mc' if app=='memcached' else 'rd';records=[]
    blocks=range(1,6) if stage_name=='held' else [1,2]
    for b in blocks:
        seed=({'reference':73900,'grid':74000,'held':74100}[stage_name] if app=='memcached' else (74300 if stage_name=='reference' else 74200))+b
        def dedicated():
            with period('linux'):go(f'pk-{ab}-ded-b{b}','dedicated',[],0,'sync',seed,12)
        if stage_name=='held' and b%2:dedicated()
        roles=['four'] if stage_name=='reference' else ROLES[(b-1)%3:]+ROLES[:(b-1)%3]
        rates=([20000] if stage_name=='reference' else [16000] if stage_name=='held' else RATES if b%2 else RATES[::-1])
        for role in roles:
            prefix=f'pk-{ab}-{stage_name}-b{b}-{role}'
            with receivers(role,b,prefix,f,app) as epochs:
                for total in rates:
                    phases=[x for x in (['sync','stagger'] if (b+roles.index(role))%2 else ['stagger','sync']) if selected is None or x in selected]
                    for phase in phases:
                        name=f'{prefix}-{phase}-{total}'
                        r=one(name,role,b,seed,total,phase,epochs,6 if stage_name!='held' else 12,app)
                        records.append(r);dump(out/f'{ab}-{stage_name}-progress.json',records)
        if stage_name=='held' and not b%2:dedicated()
    dump(out/f'{ab}-{stage_name}.json',records)
def analyze(app,stage_name):
    ab='mc' if app=='memcached' else 'rd';out=raw/'packing';rows=[]
    records=read(out/f'{ab}-{stage_name}.json')
    epoch_hits=Counter()
    for r in records:
        d=raw/'capacity'/r['case'];metric=reduce_trial(raw,d);ev=read(d/'provenance.json')
        for s,service_stats in zip(ev['services'],read(d/'analysis.json')['services'],strict=True):
            epoch_hits[s['epoch']]+=service_stats['scheduled']-service_stats['failed']
        if app=='memcached':valid,reasons=scheduler_proof(d,'other')
        else:
            valid=all(read(raw/x['epoch']/'receipt.json')['reason']=='requested' and not read(raw/x['epoch']/'receipt.json')['errors'] for x in ev['services']);reasons=[]
        norm=None
        if stage_name=='held' and metric['role']=='shared':norm=reduce_trial(raw,raw/'capacity'/f"pk-{ab}-ded-b{r['block']}")['verified_mib_s']
        rows.append(dict(**r,verified_placement=valid,invalid_epochs='|'.join(reasons),
                         work_fraction=metric['verified_mib_s']/norm if norm and metric['verified_mib_s'] is not None else None,
                         **{k:v for k,v in metric.items() if k!='case'}))
    epoch_counts={}
    for ep,expected in sorted(epoch_hits.items()):
        path=raw/ep
        files,keys=(('start-stats.json','end-stats.json'),('get_hits','get_misses','evictions')) if app=='memcached' else (('info-start.json','info-end.json'),('keyspace_hits','keyspace_misses','evicted_keys'))
        start,end=(read(path/name) for name in files)
        deltas=[int(end[k])-int(start[k]) for k in keys]
        epoch_counts[ep]=dict(expected_hits=expected,observed=dict(zip(keys,deltas)),matched=deltas==[expected,0,0])
    dump(out/f'{ab}-{stage_name}-counters.json',epoch_counts)
    for row in rows:
        proofs=read(raw/'capacity'/row['case']/'provenance.json')['services']
        row['counters_matched']=all(epoch_counts[s['epoch']]['matched'] for s in proofs)
    table(out/f'{ab}-{stage_name}.csv',rows)
    if stage_name=='held':
        refs=list(csv.DictReader((out/f'{ab}-reference.csv').open()));decisions={}
        for phase in sorted({r['phase'] for r in records}):
            rr=[r for r in refs if r['phase']==phase]
            reference=len(rr)==2 and all(r['measurement_status']=='ok' and r['counters_matched']=='True' and r['verified_placement']=='True' and int(r['failed'])==0 and float(r['min_first_pacing'])>=.99 and float(r['min_achieved_pct'])>=98 for r in rr)
            z={}
            for config in ROLES:
                got=[r for r in rows if r['phase']==phase and r['config']==config]
                if len(got)!=5:raise ValueError('five matched blocks required')
                z[config]=sum(r['gate'] and r['counters_matched'] and r['verified_placement'] and (config!='threebatch' or r['work_fraction'] is not None and r['work_fraction']>=.80) for r in got)
            decisions[phase]=dict(reference=reference,passing_blocks=z,meets_contract=reference and z['four']==5 and z['threebatch']==5)
        dump(out/f'{ab}-decisions.json',decisions)
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=['stage','run','analyze']);p.add_argument('stage',nargs='?',choices=['held','grid','reference']);p.add_argument('--app',choices=['memcached','redis'],default='memcached');a=p.parse_args()
    if a.action=='stage':stage()
    elif a.action=='analyze':analyze(a.app,a.stage)
    else:
        selection=None
        if a.app=='redis':selection=[k for k,v in read(raw/'packing/mc-decisions.json').items() if v['meets_contract']]
        if selection is None or selection:run(a.stage,a.app,selection)

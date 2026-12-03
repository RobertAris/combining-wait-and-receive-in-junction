"""Tune the stock receiver to co-tenancy's whole-service objective on separate blocks."""
import argparse
import contextlib
import itertools
import json
import sys
import time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'burst'))
from capacity_campaign import go,summarize
from capacity_trial import case
from compare_capacity import read,reduce_trial
from remote_trial import check_live,dump,raw,service,sha
from stack_period import period,policy
from summary_tables import table
OUT=raw/'net-capacity'
OPTIONS=list(itertools.product(['original','minimum'],[0,25,50]))
PORT=44171

def select(rows):
    accepted=[]
    for mod,busy in OPTIONS:
        matched=[r for r in rows if (r['moderation'],r['busy'])==(mod,busy)]
        if len(matched)!=4:raise ValueError('incomplete discovery matrix')
        if all(r['qualified'] and (r['role']=='isolated' or r['work_fraction']>=.5) for r in matched):
            worst=max(max(r['first_p99_us'],r['all_p99_us']) for r in matched)
            accepted.append(dict(moderation=mod,busy=busy,worst_us=worst))
    if not accepted:
        f=read(raw/'freeze.json')
        return dict(moderation=f['moderation'],busy=f['busy'],eligible=accepted,fallback=True)
    best=min(r['worst_us'] for r in accepted)
    choice=min((r for r in accepted if r['worst_us']<=best+5),key=lambda r:(r['moderation']!='original',r['busy']))
    return dict(**choice,eligible=accepted,fallback=False)

def reduce(stage):
    records=read(OUT/(stage+'.json'));rows=[]
    for record in records:
        d=raw/'capacity'/record['trial'];r=reduce_trial(raw,d)
        run=read(d/'trial.json');src=read(d/'provenance.json')
        if (len(src['services'])!=1 or run['seed']!=record['seed'] or run['rate']!=4000 or run['role']!=record['role']
            or len(run['services'])!=1 or run['services'][0]['port']!=PORT or src['services'][0]['epoch']!='services/'+record['epoch']):raise ValueError('trial identity')
        policy_dir=raw/'policies'/record['token']
        req=read(policy_dir/'request.json');close=read(policy_dir/'closed.json')
        if req['moderation']!=record['moderation'] or req['busy']!=record['busy'] or close.get('pending'):raise ValueError('policy receipt')
        den=reduce_trial(raw,raw/'capacity'/record['den'])
        ratio=r['verified_mib_s']/den['verified_mib_s'] if r['role']=='shared' else None
        qualified=(r['measurement_status']=='ok' and r['failed']==0 and r['min_first_pacing']>=.99 and r['min_achieved_pct']>=98)
        rows.append(dict(**record,**{k:v for k,v in r.items() if k!='role'},work_fraction=ratio,qualified=qualified))
    table(OUT/(stage+'.csv'),rows);return rows

def run(stage):
    check_live();OUT.mkdir(exist_ok=True)
    configs=OPTIONS if stage=='discovery' else [(read(OUT/'selection.json')['moderation'],read(OUT/'selection.json')['busy'])]
    records=[]
    for b in (range(1,3) if stage=='discovery' else range(1,6)):
        seed=(75600 if stage=='discovery' else 75700)+b
        prefix=f'net-{stage}-b{b}';den=prefix+'-ded';duration=6 if stage=='discovery' else 12
        def dedicated():
            with period('linux'):go(den,'dedicated',[],0,'sync',seed,12)
        if b%2:dedicated()
        for mod,busy in configs if b%2 else configs[::-1]:
            root=prefix+'-'+mod+str(busy);ep=root+'-'+str(time.time_ns())[-9:]
            with period('linux'),policy(mod,busy) as token,service('linux',ep,PORT) as epoch:
                for role in (['isolated','shared'] if (b+OPTIONS.index((mod,busy)))%2 else ['shared','isolated']):
                    name=root+'-'+role
                    d=case(name,role,[PORT],4000,'sync',seed,duration,epochs=[epoch])
                    print(name,summarize(d)['pass_all'],flush=True)
                    records.append(dict(trial=name,stage=stage,epoch=ep,token=token,block=b,role=role,moderation=mod,busy=busy,seed=seed,den=den))
                    dump(OUT/(stage+'-progress.json'),records)
        if not b%2:dedicated()
    dump(OUT/(stage+'.json'),records)
    rows=reduce(stage)
    if stage=='discovery':dump(OUT/'selection.json',select(rows))
    else:
        passing={role:sum(r['gate'] and (role=='isolated' or r['work_fraction']>=.5) for r in rows if r['role']==role) for role in ['shared','isolated']}
        dump(OUT/'decision.json',dict(passing=passing,fixed_point=all(v==5 for v in passing.values())))

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=['run','analyze']);p.add_argument('stage',choices=['discovery','held']);args=p.parse_args()
    if args.action=='run':run(args.stage)
    else:reduce(args.stage)

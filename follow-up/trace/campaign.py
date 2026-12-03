"""Verified resident-read projection with trace-derived order and separate modeled arrivals."""
import argparse
import contextlib
import csv
import json
import math
import sys
import tempfile
import time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'burst'))
from capacity_campaign import go
from capacity_trial import case,schedule
from field_model import make
from remote_trial import raw,check_live,client,clroot,get,sha,dump,stats,service
from stack_period import period,policy

PORT=44395
def inputs(block):
    base=raw/'trace-profile/windows'/str(block)
    meta=json.loads((base/'selection.json').read_text())
    for name in ['sequence.txt','catalog.tsv']:
        if sha(base/name)!=meta[name+'_sha256']:raise ValueError('trace input digest')
    return base,meta
def build(path,b,model,reserve=False):
    base,_=inputs(b);seq=list(map(int,(base/'sequence.txt').read_text().splitlines()))
    with tempfile.TemporaryDirectory() as d:
        orig=Path(d)/'base.tsv'
        if model=='train':schedule(orig,4000,25,0,1,'sync',69700+b)
        elif model=='etc':make(orig,69700+b,4,count=100000)
        else:raise ValueError(model)
        with orig.open() as f,path.open('x',newline='') as o:
            r=csv.DictReader(f,delimiter='\t')
            w=csv.DictWriter(o,fieldnames=r.fieldnames,delimiter='\t',lineterminator='\n');w.writeheader()
            for x,key in zip(r,seq,strict=True):
                x['key']=key
                if reserve:x['offset_ns']=int(x['offset_ns'])*4//5
                w.writerow(x)
def run():
    check_live();f=json.loads((raw/'freeze.json').read_text());out=raw/'trace-runs';out.mkdir(exist_ok=True)
    records=[]
    for b in range(1,6):
        _,meta=inputs(b);dg=meta['catalog.tsv_sha256']
        for stack in (['linux','junction'] if b%2 else ['junction','linux']):
            def dedicated():
                with period('linux'):go(f'trace-ded-b{b}','dedicated',[],0,'sync',69700+b,12)
            if stack=='linux' and b%2:dedicated()
            shapes=[('held',1)]
            if stack=='linux' and b in [1,5]:shapes.append(('reference',4))
            for purpose,threads in shapes:
                ep=f'trace-{stack}-{purpose}-b{b}-'+str(time.time_ns())[-9:]
                with period(stack),(policy(f['moderation'],f['busy']) if stack=='linux' else contextlib.nullcontext()),service(stack,ep,PORT,seconds=900,threads=threads) as epoch:
                    pre=json.loads(get(client,['python3',clroot+'/preload.py',str(PORT),clroot+'/catalogs/'+dg+'.tsv',dg],timeout=110))
                    if pre['stored']!=meta['unique_variants'] or pre['catalog_sha256']!=dg:raise ValueError('preload mismatch')
                    dump(epoch/'trace-preload.json',pre)
                    for model in (['train','etc'] if b%2 else ['etc','train']):
                        roles=['isolated'] if stack=='junction' or purpose=='reference' else (['isolated','shared'] if b%2 else ['shared','isolated'])
                        for role in roles:
                            name=f'trace-b{b}-{stack}-{purpose}-{model}-{role}';folder=raw/'capacity'/name
                            if not folder.exists():
                                begin=stats(PORT);reserve=purpose=='reference'
                                builder=lambda p,*args:build(p,b,model,reserve)
                                seconds=(25 if model=='train' else 9)
                                case(name,role,[PORT],0,model,69700+b,seconds,make_schedule=builder,epochs=[epoch],group_program='trace_group.py',catalog_digest=dg)
                                end=stats(PORT)
                                delta={k:int(end[k])-int(begin[k]) for k in ('cmd_get','get_hits','get_misses','evictions')}
                                dump(folder/'service-counters.json',dict(before=begin,after=end,delta=delta))
                            delta=json.loads((folder/'service-counters.json').read_text())['delta']
                            ident,=json.loads((folder/'provenance.json').read_text())['services']
                            records.append(dict(id=name,stack=stack,role=role,block=b,purpose=purpose,model=model,
                                                epoch=ident['epoch'],counts_verified=delta==dict(cmd_get=100000,get_hits=100000,get_misses=0,evictions=0)))
                            dump(out/'progress.json',records)
                            print(name,delta,flush=True)
            if stack=='linux' and b%2==0:dedicated()
    dump(out/'manifest.json',records)
def analyze():
    from renewal_metrics import verified
    from compare_capacity import reduce_trial
    import numpy as np
    out=raw/'trace-runs';records=json.loads((out/'manifest.json').read_text());assert len(records)==34
    rows=[]
    for r in records:
        b=r['block'];folder=raw/'capacity'/r['id']
        obs,work=verified(raw,folder,lambda p:build(p,b,r['model'],r['purpose']=='reference'))
        obs=np.array(obs);assert len(obs)==100000
        denom=reduce_trial(raw,raw/'capacity'/f'trace-ded-b{b}')['verified_mib_s']
        def p99(v):
            z=np.quantile(v,.99,method='inverted_cdf')
            return float(z) if math.isfinite(z) else None
        first=obs[obs[:,1]==1];v=obs[:,2];last=(obs[-1,0]-obs[0,0])/1e9
        rows.append(dict(**r,n=len(obs),n_first=len(first),first_definition='train start' if r['model']=='train' else 'unscaled gap >=100 us',
                        all_p99_us=p99(v),first_p99_us=p99(first[:,2]),failed=int(np.isinf(v).sum()),misses=int((v>200).sum()),
                        first_within_10us=float(np.mean(first[:,3]<=10)),offered_rps=(len(obs)-1)/last,
                        dedicated_mib_s=denom,work_fraction=work['verified_mib_s']/denom if work['verified_mib_s'] is not None else None,**work))
    with (out/'blocks.csv').open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=rows[0]);w.writeheader();w.writerows(rows)
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=['run','analyze'])
    (run if p.parse_args().action=='run' else analyze)()

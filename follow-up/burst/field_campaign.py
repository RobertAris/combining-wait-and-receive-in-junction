"""Run the published marginal arrival model separately from the controlled-train estimands."""
import contextlib,csv,json,math,sys,time
from collections import defaultdict
from pathlib import Path
from field_model import make
from capacity_trial import case
from stack_period import period,policy
from remote_trial import raw,service,dump,check_live,sha
def trial(role,stack,seed,scale,epoch,port):
    ident=f'etc-{stack}-{role}-b{seed-68700}-x{scale}'
    folder=raw/'capacity'/ident
    if not folder.exists():
        def builder(path,*args):make(path,seed,scale)
        case(ident,role,[port],0,'etc',seed,math.ceil(4.1*scale),make_schedule=builder,epochs=[raw/'services'/epoch])
    j=json.loads((folder/'trial.json').read_text())
    assert j['finished'] and j['phase']=='etc'
    identity,=json.loads((folder/'provenance.json').read_text())['services']
    recorded=raw/identity['epoch']/'verified-server.json';proof=json.loads(recorded.read_text())
    if (sha(recorded)!=identity['receipt_sha256'] or identity['pid']!=proof['pid'] or
        identity['port']!=port or proof['port']!=port or proof['stack']!=stack):
        raise ValueError('field service epoch mismatch')
    return ident,proof['instance']
def run():
    check_live();f=json.loads((raw/'freeze.json').read_text());records=[]
    from capacity_campaign import go
    for b in range(1,6):
        def dedicated():
            with period('linux'):
                go(f'etc-dedicated-b{b}','dedicated',[],0,'sync',68700+b,12)
        for stack in (('linux','junction') if b%2 else ('junction','linux')):
            if stack=='linux' and b%2:dedicated()
            ep=f'etc-{stack}-b{b}-'+str(time.time_ns())[-8:]
            with period(stack),(policy(f['moderation'],f['busy']) if stack=='linux' else contextlib.nullcontext()),service(stack,ep,44391):
                for scale in ([1,4] if b%2 else [4,1]):
                    roles=(['shared','isolated'] if b%2 else ['isolated','shared']) if stack=='linux' else ['isolated']
                    for role in roles:
                        ident,source_epoch=trial(role,stack,68700+b,scale,ep,44391);records.append(dict(id=ident,stack=stack,role=role,block=b,scale=scale,epoch=source_epoch))
                        dump(raw/'etc-progress.json',records)
                        print(ident,flush=True)
            if stack=='linux' and not b%2:dedicated()
    dump(raw/'etc-manifest.json',records)
def analyze():
    import numpy as np
    records=json.loads((raw/'etc-manifest.json').read_text());assert len(records)==30
    pooled=defaultdict(list);scores=[];groups=['all','<100','100–249','250–999','≥1000']
    def pct(x,q):return float(np.partition(x,math.ceil(q*len(x))-1)[math.ceil(q*len(x))-1]) if len(x) else math.inf
    def summary(lat,lag):
        x=pct(lat,.99)
        return dict(n=len(lat),failed=int(np.isinf(lat).sum()),target_misses=int((lat>200).sum()),p99_us=x if len(lat)>=1000 and math.isfinite(x) else None,first_within_10us=float(np.mean(lag<=10)) if len(lag) else None)
    for r in records:
        d=raw/'capacity'/r['id'];data=[];last=0
        from renewal_metrics import verified
        from compare_capacity import reduce_trial
        obs,work=verified(raw,d,lambda p:make(p,68700+r['block'],r['scale']))
        dedicated=reduce_trial(raw,raw/'capacity'/f"etc-dedicated-b{r['block']}")['verified_mib_s']
        work['dedicated_mib_s']=dedicated
        work['work_fraction']=work['verified_mib_s']/dedicated if work['verified_mib_s'] is not None else None
        for offset,pos,lat,lag in obs:
            base_gap=(offset-last)/(r['scale']*1000);last=offset
            group=1 if base_gap<100 else 2 if base_gap<250 else 3 if base_gap<1000 else 4
            data.append((group,lat,lag))
        v=np.asarray(data);assert len(v)==200000
        for i,g in enumerate(groups):
            a=v if i==0 else v[v[:,0]==i];scores.append(dict(**r,stratum=g,**work,**summary(a[:,1],a[:,2])))
            pooled[r['stack'],r['role'],r['scale'],g].append(a[:,1:])
    dest=raw/'etc-analysis';dest.mkdir(exist_ok=True)
    agg=[]
    for (stack,role,scale,g),values in pooled.items():
        a=np.concatenate(values);agg.append(dict(stack=stack,role=role,scale=scale,stratum=g,**summary(a[:,0],a[:,1])))
    for name,rows in [('blocks',scores),('pooled',agg)]:
        with (dest/(name+'.csv')).open('w',newline='') as f:w=csv.DictWriter(f,fieldnames=rows[0]);w.writeheader();w.writerows(rows)
if __name__=='__main__':
    import argparse
    p=argparse.ArgumentParser();p.add_argument('action',choices=['run','analyze']);a=p.parse_args();(run if a.action=='run' else analyze)()

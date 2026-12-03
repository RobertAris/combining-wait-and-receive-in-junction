"""Reconstruct matched scheduling and Redis deployment screens from the raw artifacts."""
import argparse
import csv
import json
import re
import statistics
import tarfile
from pathlib import Path
from compare_capacity import read, reduce_trial, digest
from remote_trial import raw
from capacity_campaign import SHAPES

def table(path,rows):
    with path.open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=rows[0]);w.writeheader();w.writerows(rows)
def scheduler_proof(d,pol):
    provenance=read(d/'provenance.json')
    good=True;reasons=[]
    for s in provenance['services']:
        ep=raw/s['epoch'];proof=read(ep/'verified-server.json')
        if proof.get('foreground_policy')!=pol:raise ValueError('incorrect foreground policy '+d.name)
        if pol:
            with tarfile.open(ep/'host.tar.gz','r:gz') as t:
                stop=json.load(t.extractfile('./stop.json'));launch=json.load(t.extractfile('./launch.json'))
                if stop['scheduling_degraded'] or stop['reason']!='requested':
                    good=False;reasons.append(s['epoch'])
                assert launch['foreground_policy']==pol and launch['target_scheduling']==proof['target_scheduling']
    return good,reasons
def sched():
    out=raw/'scheduling';vals=[]
    for d in sorted((raw/'capacity').iterdir()):
        if not d.is_dir() or not d.name.startswith(('rrcal-','scf-','scg-','scr-')):continue
        name=d.name;stage=name.split('-')[0];shape=next(k for k in SHAPES if '-'+k+'-' in name)
        b=int(re.search(r'-b(\d+)',name)[1]);prov=read(d/'provenance.json');r=reduce_trial(raw,d)
        pol='rr' if stage=='rrcal' or '-rr-' in name else 'other' if '-other-' in name else None
        qualified,issues=scheduler_proof(d,pol)
        cpu=prov['background_cpu'];denom=None
        if r['role']=='shared' and stage=='scf':
            den=raw/'capacity'/f'scf-{shape}-b{b}-ded{cpu}'
            if read(den/'provenance.json')['background_cpu']!=cpu:raise ValueError('wrong normalization CPU')
            denom=reduce_trial(raw,den)['verified_mib_s']
        vals.append(dict(stage=stage,shape=shape,block=b,foreground_policy=pol or 'standard',worker_cpu=cpu if r['role']!='isolated' else None,
                         scheduling_qualified=qualified,degraded_epochs='|'.join(issues),dedicated_mib_s=denom,
                         work_fraction=r['verified_mib_s']/denom if denom and r['verified_mib_s'] is not None else None,**r))
    table(out/'blocks.csv',vals)
    return vals
def redis():
    out=raw/'redis-runs';records=read(out/'manifest.json');vals=[]
    for idx in records:
        d=raw/'capacity'/idx['name'];r=reduce_trial(raw,d)
        epochs=read(d/'provenance.json')['services']
        for x in epochs:
            ep=raw/x['epoch'];end=read(ep/'controller-end.json');receipt=read(ep/'receipt.json')
            if end['exit'] or end['issues'] or not end['ready'] or receipt['pid']!=x['pid'] or receipt['reason']!='requested' or receipt['errors']:raise ValueError('Redis custody or exit')
        if idx['role']=='shared':
            dedicated=reduce_trial(raw,raw/'capacity'/f"redis-{idx['shape']}-ded-b{idx['block']}")['verified_mib_s']
        else:dedicated=None
        vals.append(dict(shape=idx['shape'],level=idx['level'],block=idx['block'],counters_verified=idx['counters_verified'],
                         work_fraction=r['verified_mib_s']/dedicated if dedicated and r['verified_mib_s'] is not None else None,**r))
    table(out/'blocks.csv',vals);return vals
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('study',choices=['scheduling','redis']);a=p.parse_args();(sched if a.study=='scheduling' else redis)()

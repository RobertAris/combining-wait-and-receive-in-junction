"""Execute an immutable sequence of stock-policy comparisons and preserve each completed cell."""
import argparse
import hashlib
import json
import os
from pathlib import Path
from configs import MODES, OUT, phase
from study import PORT, analyze, check_live, dump, measure, service, verified_den
from worker_profiles import verify_config


def treatment(mode, delay=10):
    if mode not in MODES or delay not in (1,10):
        raise ValueError('invalid stock policy')
    return dict(label=mode if delay==10 else mode+'be'+str(delay),mode=mode,be_delay=delay)


def freeze(name, cells, reference, stage):
    if not name.isalnum() or len(name)>8 or stage not in ('calibration','held'):
        raise ValueError('invalid plan name or stage')
    folder=OUT/'plans';folder.mkdir(exist_ok=True)
    path=folder/(name+'.json')
    plan=dict(name=name,stage=stage,reference=reference,output='file',cells=cells)
    data=(json.dumps(plan,indent=2)+'\n').encode()
    if path.exists():
        if path.read_bytes()!=data:raise ValueError('frozen plan differs')
    else:
        with path.open('xb') as stream:stream.write(data)
    return path


def cells_for(arms, blocks, rate, held=False):
    out=[]
    for i,b in enumerate(blocks):
        if held:
            if len(arms)!=2 or blocks!=list(range(1,11)):raise ValueError('held pair design')
            order=arms if b%2 else arms[::-1]
        else:
            offset=i%len(arms);order=arms[offset:]+arms[:offset]
            if i%2:order=order[::-1]
        for arm in order:
            out.append(dict(**arm,block=b,rate=rate,seed=(78100 if held else 77700)+b))
    return out


def run(path):
    check_live()
    plan=json.loads(path.read_bytes());stage=plan['stage'];name=plan['name']
    if path.resolve()!=(OUT/'plans'/(name+'.json')).resolve():raise ValueError('unknown plan location')
    if stage=='held':
        from deployment import check_lock
        check_lock(path.resolve())
    if plan['output']!='file':raise ValueError('worker capture profile')
    os.environ['JUNCTION_WORKER_OUTPUT']='file'
    receipt=OUT/(name+'-plan-sha256.txt');digest=hashlib.sha256(path.read_bytes()).hexdigest()
    if receipt.exists() and receipt.read_text().strip()!=digest:raise ValueError('plan changed')
    receipt.write_text(digest+'\n')
    progress=OUT/(name+'-progress.json')
    records=json.loads(progress.read_text()) if progress.exists() else []
    for cell in plan['cells']:
        b=cell['block'];m=cell['mode'];label=cell['label'];rate=cell['rate'];seed=cell['seed']
        token=f'jf-{name}-b{b}-{label}'
        if any(r['epoch']==token for r in records):
            found=[r for r in records if r['epoch']==token]
            if len(found)!=2 or {r['co'] for r in found}!={True,False}:raise ValueError('partial cell in progress')
            continue
        if stage=='held' and seed!=78100+b:raise ValueError('held seed')
        if stage=='calibration' and seed not in (77707,77708,77709):raise ValueError('calibration seed')
        if treatment(m,cell['be_delay'])['label']!=label:raise ValueError('treatment identity mismatch')
        os.environ['JUNCTION_BE_QDELAY']=str(cell['be_delay'])
        den=token+'-ded';rows=[]
        with phase(m):
            if b%2:verified_den(den,m)
            with service('junction',token,PORT,seconds=600,junction_profile=m) as ep:
                for co in ([False,True] if b%2 else [True,False]):
                    run_id=token+('-co' if co else '-alone')
                    measure(run_id,m,ep,rate,seed,co,retain_failed=stage=='held')
                    if co:verify_config(run_id,m,'file',cell['be_delay'])
                    rows.append(dict(case=run_id,epoch=ep.name,co=co,stage=stage,block=b,
                                     mode=m,treatment=label,rate=rate,seed=seed,ded=den,
                                     be_delay=cell['be_delay'],output='file',plan_sha256=digest))
            if not b%2:verified_den(den,m)
            verify_config(den,m,'file',cell['be_delay'])
        records.extend(rows);dump(progress,records)
        print(stage,token,flush=True)
    manifest=OUT/(name+'-cells.json');dump(manifest,records)
    return analyze(manifest,OUT/(name+'-cells.csv'),plan['reference'])


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('plan',type=Path)
    run(p.parse_args().plan)

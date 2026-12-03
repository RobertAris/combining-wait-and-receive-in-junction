"""Independent calibration and five-launch confirmation of the first-GET contrasts."""
import contextlib
import csv
import json
import time
from pathlib import Path
from primary_campaign import calibration_round, existing_case
from quick import summarize,pct
from remote_trial import check_live, dump, raw, service, sha
from stack_period import period, policy

def qualified(item, near):
    return (item['near']==near and item['exit']==0 and not item['summary']['errors']
            and all(a['released_within_10us']>=.99 for a in item['summary']['arms'].values())
            and all(item['summary']['arms'][k]['precursor_drained']>=.95 for k in 'BC'))

def run():
    check_live()
    out=raw/'confirmation';out.mkdir(exist_ok=True)
    f=json.loads((raw/'freeze.json').read_text())
    mod,busy=f['moderation'],f['busy']; port=44392
    rounds=[]
    for b in [1,2]:
        for stack in (['linux','junction'] if b==1 else ['junction','linux']):
            rounds.append(calibration_round(stack,f'confirm-near-{stack}-{b}',mod,busy,b,
                         [150,200] if b==1 else [200,150],port,68100+b,n=200))
    for r in rounds:
        if not r.get('complete'):raise RuntimeError('incomplete confirmation calibration '+r['tag'])
    candidates=[]
    for near in [150,200]:
        items=[x for r in rounds for x in r['runs'] if x['near']==near]
        if len(items)==8 and all(qualified(x,near) for x in items):candidates.append(near)
    selection=dict(candidates=candidates,near=min(candidates,default=None),calibration=[r['tag'] for r in rounds])
    dump(out/'selection.json',selection)
    if not candidates:return
    near=candidates[0]
    refs=[calibration_round('linux',f'confirm-reserve-{b}',mod,busy,b,[near],port,68110+b,threads=4,speed=1.25,n=400) for b in [1,2]]
    selection['headroom']=all(r['complete'] and len(r['runs'])==2 and all(x['exit']==0 and not x['summary']['errors']
            and all(v['released_within_10us']>=.99 for v in x['summary']['arms'].values()) for x in r['runs']) for r in refs)
    dump(out/'selection.json',selection)
    allrows=[]
    for b in range(1,6):
        for stack in (['linux','junction'] if b%2 else ['junction','linux']):
            dst=out/f'b{b}-{stack}.json'
            if not dst.exists():
                ep=f'cf-{stack}-b{b}-'+str(time.time_ns())[-8:]
                rows=[]
                with period(stack),(policy(mod,busy) if stack=='linux' else contextlib.nullcontext()),service(stack,ep,port):
                    for gap in ([250,1000] if b%2 else [1000,250]):
                        rows.append(existing_case(f'{ep}-g{gap}',stack,ep,port,b,gap,near,1000,(68200 if gap==250 else 68300)+b))
                dump(dst,rows)
            allrows.extend(json.loads(dst.read_text()))
    dump(out/'manifest.json',allrows)
    analyze()

def analyze():
    out=raw/'confirmation'
    allrows=json.loads((out/'manifest.json').read_text())
    selection=json.loads((out/'selection.json').read_text())
    near=allrows[0]['near_us']
    if len(allrows)!=20 or any(r['near_us']!=near for r in allrows):
        raise ValueError('unexpected held confirmation manifest')
    results=[]
    for row in allrows:
        for path in ['schedule','raw']:
            assert sha(raw/row[path])==row[path+'_sha256']
        q=summarize(raw/row['raw'])
        release={a:[] for a in 'ABC'}
        with (raw/row['raw']).open() as inp:
            for r in csv.DictReader(inp):
                if r['position']=='1':
                    release[r['arm']].append((int(r['completion_ns'])-int(r['release_ns']))/1000 if r['status']=='ok' else float('inf'))
        for arm,m in q['arms'].items():
            results.append(dict(stack=row['stack'],block=row['block'],gap=row['gap_us'],near=near,arm=arm,
                       epoch=row['epoch'],release_p99_us=pct(release[arm]),headroom=selection['headroom'],
                       held_cell_qualified=selection['headroom'] and row['raw_complete'] and not q['errors']
                       and all(q['arms'][a]['precursor_drained']>=.95 for a in 'BC')
                       and all(v['released_within_10us']>=.99 for v in q['arms'].values()),**m))
    def table(name,rows):
        with (out/name).open('w',newline='') as f:
            w=csv.DictWriter(f,fieldnames=rows[0]);w.writeheader();w.writerows(rows)
    table('arms.csv',results)
    lookup={(r['stack'],r['block'],r['gap'],r['arm']):r for r in results};assert len(lookup)==60
    contrasts=[]
    for stack in ['linux','junction']:
        for b in range(1,6):
            for g in [250,1000]:
                for a,c in [('B','A'),('C','B')]:
                    x=lookup[stack,b,g,a];y=lookup[stack,b,g,c]
                    contrasts.append(dict(stack=stack,block=b,gap=g,contrast=a+'-'+c,qualified=x['held_cell_qualified'],
                                     intended_p99_difference_us=x['p99_us']-y['p99_us'] if x['p99_us'] is not None and y['p99_us'] is not None else None,
                                     release_p99_difference_us=x['release_p99_us']-y['release_p99_us']))
    table('contrasts.csv',contrasts)
if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['run','analyze'],default='run',nargs='?')
    (analyze if parser.parse_args().action=='analyze' else run)()

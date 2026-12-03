"""Calibrate, freeze and execute the paired cross-stack Memcached study."""
import argparse,contextlib,json,math,subprocess,time
from pathlib import Path
from remote_trial import raw,dump,service,single
from quick import summarize
from stack_period import period,policy
def inspect_trial(x):
    m=summarize(raw/x['raw'])
    assert m['total']==x['cycles_per_arm']*27 and set(m['arms'])==set('ABC')
    return m
def existing_case(ident,stack,ep,port,block,gap,near,n,seed,speed=1):
    receipt=raw/'trials'/ident/'trial.json'
    if receipt.exists():
        j=json.loads(receipt.read_text())
        if not all(j.get(k)==v for k,v in dict(stack=stack,epoch=ep,block=block,gap_us=gap,near_us=near,seed=seed,port=port,scale=speed).items()) or not j.get('raw_sha256'):
            raise ValueError('partial or different trial: '+ident)
        return j
    return single(ident,stack,ep,port,block,gap,near,n,seed,speed)
def calibration_round(stack,tag,moderation,busy,rep,nears,port,seed,threads=1,speed=1,n=160):
    out=raw/'calibration';out.mkdir(exist_ok=True,parents=True)
    record=out/(tag+'.json')
    if record.exists():return json.loads(record.read_text())
    ep=tag+'-'+str(time.time_ns())[-8:]
    result={'stack':stack,'tag':tag,'moderation':moderation,'busy':busy,'rep':rep,'port':port,'runs':[]}
    try:
        with period(stack), (policy(moderation,busy) if stack=='linux' else contextlib.nullcontext()), service(stack,ep,port,threads=threads):
            for near in nears:
                for gap in ((250,1000) if rep%2 else (1000,250)):
                    ident=f'{ep}-n{near}-g{gap}'
                    j=existing_case(ident,stack,ep,port,0,gap,near,n,seed,speed)
                    q=inspect_trial(j)
                    result['runs'].append(dict(id=ident,near=near,gap=gap,exit=j['exit'],summary=q))
        result['complete']=True
    except (RuntimeError,ValueError,AssertionError,OSError,subprocess.SubprocessError) as exc:
        result.update(complete=False,error=repr(exc))
    dump(record,result);print(tag,result['complete'],result.get('error',''),flush=True)
    return result
def scores(rounds,choices):
    score={}
    for mod,busy in choices:
        relevant=[r for r in rounds if (r['moderation'],r['busy'])==(mod,busy)];p=[]
        if len({r['rep'] for r in relevant})<2:continue
        for r in relevant:
            if not r['complete'] or not r['runs']:break
            for item in r['runs']:
                s=item['summary']
                if item['exit'] or s['errors'] or any(a['released_within_10us']<.99 for a in s['arms'].values()):p.append(math.inf)
                else:p.extend(a['p99_us'] for a in s['arms'].values())
        else:
            if p and math.isfinite(max(p)):score[mod,busy]=max(p)
    if not score:return ('original',0),{}
    best=min(score.values())
    cheap=min((k for k,v in score.items() if v<=best+5),key=lambda k:(k[0]!='original',k[1]))
    return cheap,{f'{k[0]}-{k[1]}':v for k,v in score.items()}
def freeze():
    output=raw/'freeze.json'
    if output.exists():return json.loads(output.read_text())
    round1=[]
    for rep in (1,2):
        for mod in (('original','minimum') if rep==1 else ('minimum','original')):
            round1.append(calibration_round('linux',f'mod-{mod}-{rep}',mod,0,rep,[50],43051,412600+rep))
    (mod,_),moderation_scores=scores(round1,[('original',0),('minimum',0)])
    round2=[]
    for rep in (1,2):
        for busy in ((0,25,50) if rep==1 else (50,25,0)):
            round2.append(calibration_round('linux',f'poll-{mod}-{busy}-{rep}',mod,busy,rep,[50],43051,412603+rep))
    (mod,busy),busy_scores=scores(round2,[(mod,i) for i in (0,25,50)])
    timing=[]
    for stack in ['linux','junction']:
        for rep in (1,2):
            timing.append(calibration_round(stack,f'near-{stack}-{rep}',mod,busy,rep,[25,50,100] if rep==1 else [100,50,25],43051,412606+rep))
    passing=[]
    for near in [25,50,100]:
        items=[(r,x) for r in timing for x in r['runs'] if x['near']==near]
        if len(items)==8 and all(r['complete'] and x['exit']==0 and not x['summary']['errors'] and all(x['summary']['arms'][arm]['precursor_drained']>=.95 for arm in 'BC') for r,x in items):passing.append(near)
    assert any(r['complete'] for r in timing if r['stack']=='junction') and any(r['complete'] for r in timing if r['stack']=='linux'), 'stack launch failure; inspect calibration before primary'
    near=passing[0] if passing else 100
    control=[]
    for rep in (1,2):
        control.append(calibration_round('linux',f'reserve-linux-{rep}',mod,busy,rep,[near],43052,412610+rep,threads=4,speed=1.25,n=400))
    good=all(r['complete'] and len(r['runs'])==2 and all(x['exit']==0 and not x['summary']['errors'] and all(a['released_within_10us']>=.99 for a in x['summary']['arms'].values()) for x in r['runs']) for r in control)
    f=dict(moderation=mod,busy=busy,moderation_scores=moderation_scores,busy_scores=busy_scores,near=near,near_pass=passing,high_headroom_qualified=good,time=time.time());dump(output,f);print(f,flush=True);return f
def primary(f):
    log=raw/'primary-epochs';log.mkdir(exist_ok=True)
    records=[]
    for i in range(5):
        for stack in (('linux','junction') if i%2==0 else ('junction','linux')):
            blocks=[2*i+1,2*i+2];doc=log/f'g{i+1}-{stack}.json'
            if doc.exists():records.extend(json.loads(doc.read_text())['records']);continue
            ep=f'held-{stack}-g{i+1}-{str(time.time_ns())[-8:]}'
            rows=[]
            with period(stack), (policy(f['moderation'],f['busy']) if stack=='linux' else contextlib.nullcontext()), service(stack,ep,43071):
                for b in blocks:
                    for g in ((250,1000) if b%2 else (1000,250)):
                        j=existing_case(f'{ep}-b{b}-g{g}',stack,ep,43071,b,g,f['near'],1000,(412700 if g==250 else 412800)+b)
                        rows.append({k:j[k] for k in ('stack','block','gap_us','seed','epoch','schedule','raw','schedule_sha256','raw_sha256','exit')})
            dump(doc,dict(records=rows,epoch=ep));records.extend(rows);print(ep,len(records),flush=True)
    dump(raw/'manifest.json',dict(schema_version=1,near_us=f['near'],cycles_per_arm=1000,records=records))
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('action',choices=['freeze','primary','all']);a=p.parse_args()
    f=freeze() if a.action in ('all','freeze') else json.loads((raw/'freeze.json').read_text())
    if a.action in ('primary','all'):primary(f)

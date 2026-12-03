"""Use a matched five-block comparison only at an independently qualified upper direct rate."""
import json,sys,time
from pathlib import Path
from campaign import run,phase,base
from stage import firmware
def main():
    info=json.loads((base/'boundary-state.json').read_text());p=41600;chosen=None;extra={}
    from read_case import read
    for data in info.values():
        for samples in [data['reference'],*data['tested'].values()]:
            for i,prior in enumerate(samples):
                verified=read(base/prior['id']);assert verified['id']==prior['id'];samples[i]=verified
    for size in [4096,64]:
        d=info[str(size)]
        choices=sorted([int(k) for k,rs in d['tested'].items() if len(rs)==3 and all(r.get('timely') and r.get('sustainable') for r in rs)],reverse=True)
        for rate in choices:
            target=rate*5//4;refs=d['reference']
            if refs[0]['rate']!=target:
                refs=[]
                for b in range(1,4):
                    p+=1;refs.append(run(f'reserve-s{size}-r{target}-b{b}','linux',size,target,p))
                extra[f'{size}-{rate}']=refs
            assert len(refs)==3 and len({r['id'] for r in refs})==3 and all((r['mode'],r['size'],r['rate'])==('linux',size,target) for r in refs)
            if all(r.get('valid') and r.get('timely') and r.get('within_rate') for r in refs):
                chosen=(size,rate);break
        if chosen:break
    receipt=dict(extra_reserve=extra,chosen=chosen,trials=[])
    target=base/'comparison-state.json'
    def save():target.write_text(json.dumps(receipt,indent=2)+'\n')
    save()
    if chosen:
        phase('junction')
        size,rate=chosen
        for b,order in enumerate([('direct','wrapper','native'),('wrapper','native','direct'),('native','direct','wrapper'),('native','wrapper','direct'),('direct','native','wrapper')],1):
            for mode in order:
                p+=1;r=run(f'compare-b{b}-{mode}-s{size}-r{rate}',mode,size,rate,p)
                receipt['trials'].append(r);save()
        phase('linux')
    assert firmware()==json.loads((base/'client-stage.json').read_text())['firmware'];receipt['finished']=time.time();save()
if __name__=='__main__':main()

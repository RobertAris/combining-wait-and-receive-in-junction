"""Locate isolation bounds, test generator reserve, then repeat matched useful-work trials."""
import argparse,contextlib,csv,json,math,statistics,time
from pathlib import Path
from remote_trial import raw,dump,clroot,svcroot,check_live,server,client,get,put,sha,service
from capacity_trial import ACTIVE_EPOCHS,case
from stack_period import period,policy
from quick import pct
B=raw/'capacity';SHAPES={'one':(1,'sync'),'four-sync':(4,'sync'),'four-stagger':(4,'stagger')}
def summarize(d):
    from capacity_analysis import analyze
    data=analyze(d/'trial.json')
    dump(d/'analysis.json',data)
    per=[]
    for service_row in data['services']:
        a=service_row['all_p99_ns'];b=service_row['first_p99_ns'];frac=service_row['first_release_within_10us_pct']/100
        good=(service_row['failed']==0 and a is not None and b is not None and max(a,b)<=200000 and
              frac>=.99 and service_row['achieved_pct_of_rate'] is not None and service_row['achieved_pct_of_rate']>=98)
        per.append(dict(n=service_row['scheduled'],errors=service_row['failed'],achieved=service_row['achieved_rps'],
                        all_p99_us=a/1000 if a is not None else None,first_p99_us=b/1000 if b is not None else None,
                        first_pacing=frac,qualified=good))
    out=dict(per_service=per,pass_all=data['status']=='ok' and bool(per) and all(r['qualified'] for r in per),
             measurement_status=data['status'],verified_mib_per_s=data['useful_work']['verified_mib_per_s'] if data['useful_work'] else None,degradation=data['degradation_reasons'])
    work=data['useful_work'];window=data['common_server_window_ns']
    if work and window:
        span=window[1]-window[0]
        assert 0<work['span_ns']<=span
        out['burst_window_mib_per_s']=work['verified_bytes']*1e9/(span*2**20)
        out['sample_span_fraction']=work['span_ns']/span
    else:
        out['burst_window_mib_per_s']=None;out['sample_span_fraction']=None
    dump(d/'screen.json',out);return out
def enroll(stack,ep,ports,threads,freeze,linux_scheduler=None):
    @contextlib.contextmanager
    def scope():
        with period('linux'),policy(freeze['moderation'],freeze['busy'],lifetime=1750),contextlib.ExitStack() as x:
            epochs=[x.enter_context(service('linux',ep+'-'+str(i),port,seconds=1680,threads=threads,linux_scheduler=linux_scheduler)) for i,port in enumerate(ports)]
            token=ACTIVE_EPOCHS.set(tuple(epochs))
            try:yield epochs
            finally:ACTIVE_EPOCHS.reset(token)
    return scope()
def go(id,role,ports,rate,phase,seed,sec):
    d=B/id
    if not d.exists():d=case(id,role,ports,rate,phase,seed,sec)
    item=json.loads((d/'trial.json').read_text())
    if 'finished' not in item:raise RuntimeError('incomplete previous trial '+str(d))
    screen=summarize(d)
    print(id,screen.get('pass_all'),flush=True);return screen
def run(f,shape,action):
    count,phase=SHAPES[shape];ports=[45101+i for i in range(count)];doc=B/(shape+'-bracket.json')
    cfg={}
    if not doc.exists():
        def attempt(total):
            rate=total//count;res=[]
            for b in range(2):res.append(go(f'cal-{shape}-{total}-b{b+1}','isolated',ports,rate,phase,62100+b,6)['pass_all'])
            cfg[str(total)]=res;return all(res)
        with enroll('linux','cap-cal-'+shape+'-'+str(time.time_ns())[-8:],ports,1,f):
            low=high=None
            for total in [4000,8000,16000,32000,64000,96000,128000]:
                if attempt(total):low=total
                else:high=total;break
            if low is None:
                for total in (2000,1000):
                    if attempt(total):low=total;break
                    high=total
            if low is not None and high is not None:
                for _ in range(8):
                    if low>=.99*high:break
                    middle=((low+high)//(2*count))*count
                    if middle in (low,high):break
                    if attempt(middle):low=middle
                    else:high=middle
        upper_confirmation=[]
        if low is not None and high is not None:
            with enroll('linux','cap-confirm-'+shape+'-'+str(time.time_ns())[-8:],ports,1,f):
                for b in range(2):
                    confirm=go(f'upper-confirm-{shape}-{high}-b{b+1}','isolated',ports,high//count,phase,62900+b,6)
                    upper_confirmation.append(confirm)
        bracket=dict(shape=shape,low=low,high=high,upper_confirmation=upper_confirmation,qualified_bracket=bool(low is not None and high is not None and low>=.99*high and len(upper_confirmation)==2 and all(not x['pass_all'] and x['measurement_status']=='ok' and all(v['errors']==0 and v['first_pacing']>=.99 for v in x['per_service']) for x in upper_confirmation)),tests=cfg,criterion='All services on each of two seeds pass all prespecified gates');dump(doc,bracket)
    bracket=json.loads(doc.read_text());low=bracket['low'];high=bracket['high']
    if action=='calibrate':return
    qdoc=B/(shape+'-reserve.json')
    if not qdoc.exists():
        target=high or low or 1000;per=math.ceil((target*5/4)/count);rs=[]
        with enroll('linux','cap-ref-'+shape+'-'+str(time.time_ns())[-8:],ports,4,f):
            for b in (1,2):rs.append(go(f'ref-{shape}-{target}-b{b}','isolated',ports,per,phase,63200+b,6))
        dump(qdoc,dict(target=target,reserve_actual=per*count,runs=rs))
    if action=='reserve':return
    peak=low or 1000;quiet=4000 if peak>4000 else min((int(k) for k,v in bracket['tests'].items() if all(v)),default=1000)
    for b in range(1,6):
        ep='capacity-held-'+shape+'-b'+str(b)+'-'+str(time.time_ns())[-8:]
        if b%2:
            with period('linux'):go(f'dedicated-{shape}-b{b}','dedicated',[],0,'sync',64100+b,12)
        with enroll('linux',ep,ports,1,f):
            peak_label='peak' if bracket['qualified_bracket'] else 'candidate'
            for label,total in ([('quiet',quiet),(peak_label,peak)] if b%2 else [(peak_label,peak),('quiet',quiet)]):
                for role in (['isolated','shared'] if b%2 else ['shared','isolated']):
                    go(f'held-{shape}-b{b}-{label}-{role}',role,ports,total//count,phase,64100+b,12)
        if b%2==0:
            with period('linux'):go(f'dedicated-{shape}-b{b}','dedicated',[],0,'sync',64100+b,12)
def main():
    p=argparse.ArgumentParser();p.add_argument('--action',choices=['calibrate','reserve','all'],default='all');p.add_argument('--shape',choices=[*SHAPES,'all'],default='all');a=p.parse_args();check_live()
    B.mkdir(parents=True,exist_ok=True);f=json.loads((raw/'freeze.json').read_text())
    local=Path(__file__).with_name('background.py');put(server,local,svcroot+'/background.py');assert get(server,['sha256sum',svcroot+'/background.py']).split()[0]==sha(local)
    for shape in SHAPES if a.shape=='all' else [a.shape]:run(f,shape,a.action)
if __name__=='__main__':main()

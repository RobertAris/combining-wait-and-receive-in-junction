"""Check strict server-clock attribution, unresolved weights and interior CPU tick deltas."""
from pathlib import Path
import json
import tempfile
import summarize_profile as profile

def reject(func,*args):
    try:func(*args)
    except ValueError:return
    raise AssertionError('expected rejection')

def sample(pid,mode,t,weight,symbol,dso):
    return f" {pid}/{pid+1}  {mode}  {t//10**9}.{t%10**9:09d}:  {weight}  00000001 {symbol} ({dso})\n"

if __name__=='__main__':
    with tempfile.TemporaryDirectory() as tmp:
        p=Path(tmp);log=p/'runtime.samples.txt';lo,hi=1_000_000_000,2_000_000_000
        records=[(12,'U',lo-10,1,'before','/runtime'),(12,'U',lo,7,'at_lower','/runtime'),
                 (12,'U',lo+1,30,'run_one','/runtime'),(12,'K',lo+5,10,'[unknown]','[unknown]'),
                 (99,'U',lo+6,400,'other','/foreign'),(12,'U',hi-1,20,'run_one','/runtime'),
                 (12,'U',hi,7,'at_upper','/runtime'),(12,'U',hi+5,1,'after','/runtime')]
        log.write_text(''.join(sample(*r) for r in records))
        values=profile.summarize_samples(log,12,lo,hi)
        for key,want in dict(samples=3,period=60,unknown_samples=1,unknown_period=10,
                             non_user_samples=1,non_user_period=10).items():
            assert values[key]==want,(key,values)
        assert any(s['symbol']=='run_one' and s['period']==50 for s in values['symbols'])
        log.write_text(''.join(sample(*r) for r in records if r[2]<hi))
        reject(profile.summarize_samples,log,12,lo,hi)
        ids={'runtime':{'pid':12,'starttime':141},'iokernel':{'pid':14,'starttime':144}}
        trace=p/'cpu-trace.jsonl'
        def row(at,u,v):
            return dict(monotonic_before_ns=at,monotonic_after_ns=at+2,
                        runtime=dict(**ids['runtime'],utime=u,stime=0),
                        iokernel=dict(**ids['iokernel'],utime=v,stime=0))
        rows=[row(lo-1,1,1),row(lo+50,8,10),row(lo+500_000_050,13,60),row(hi-1,19,114)]
        trace.write_text(''.join(json.dumps(r)+'\n' for r in rows))
        values=profile.summarize_ticks(trace,ids,lo,hi,100)
        assert values['runtime']['cpu_ns']==50_000_000
        assert values['iokernel']['cpu_ns']==500_000_000
        assert abs(values['runtime']['cpu_fraction']-.1)<1e-7
        rows[2]['runtime']['starttime']=142
        trace.write_text(''.join(json.dumps(r)+'\n' for r in rows))
        reject(profile.summarize_ticks,trace,ids,lo,hi,100)
    print('Strict perf bounds and TGID, period weighting, unknown/mode overlap, trace brackets and tick units passed.')

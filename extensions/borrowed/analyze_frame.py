"""Validate every matched per-frame hold trial using the original raw time and CPU reader."""
import csv,itertools,json,statistics,sys
from pathlib import Path
import analyze_trials as primary
from run_trials import repo,run_study

def main():
    d=Path(sys.argv[1]);out=Path(sys.argv[2]);cases=json.loads((d/'study.json').read_text())['cases'];plans=json.loads((d/'commands.json').read_text());deployment=json.loads((d/'deployment.json').read_text())
    validate={(b,s,m) for b in range(1,6) for s in (64,4096) for m in ('native','borrow')}
    if len(cases)!=len(plans) or len(cases)!=20 or validate!={(c['block'],c['size'],c['variant']) for c in cases}:raise ValueError('incomplete design')
    study=json.loads((d/'study.json').read_text());matched=dict(study,cases=[dict(c,variant='native') for c in cases])
    rows=[]
    for c,t,(_,rehydrated) in zip(cases,plans,run_study.make_plan(matched,deployment),strict=True):
        argv=rehydrated['server_argv'];i=len(argv)-1-argv[::-1].index('--');argv[i+1]+='-frame';argv.insert(i,'--env=JUNCTION_HOLD_US=50');argv[-1]=c['variant']
        assert rehydrated==t and c['hold_us']==50 and (c['count'],c['warmup'],c['rate'],c['active'],c['registered'])==(10000,5000,1000,8,64)
        f=d/'runs'/c['id'];exe=json.loads((f/'execution.json').read_text())
        assert run_study.can_resume(f,c,t)
        assert [s for s in (f/'server/server.log').read_text().splitlines() if s.startswith('FRAME_HOLDS ')]==['FRAME_HOLDS 15000']
        rows.append(primary.read_trial(f,c,exe,t))
    metrics=['guest_cpu_us_per_completion','runtime_cpu_us_per_completion','iokernel_cpu_us_per_completion','intended_p99_ns','release_to_completion_p99_ns','release_delay_p99_ns','data_batches']
    pairs=[];summaries=[]
    for size in (64,4096):
        for block in range(1,6):
            pair={r['variant']:r for r in rows if r['block']==block and r['size']==size}
            pairs.append(dict(size=size,block=block,**{k:pair['borrow'][k]-pair['native'][k] for k in metrics}))
        for key in metrics:
            vals=[r[key] for r in pairs if r['size']==size]
            summaries.append(dict(size=size,metric=key,median=statistics.median(vals),minimum=min(vals),maximum=max(vals),negative=sum(v<0 for v in vals),zero=sum(v==0 for v in vals),positive=sum(v>0 for v in vals)))
    out.mkdir(parents=True,exist_ok=False)
    for name,data in [('trials',rows),('paired',pairs),('summary',summaries)]:
        with (out/(name+'.csv')).open('x',newline='') as f:
            writer=csv.DictWriter(f,fieldnames=data[0]);writer.writeheader();writer.writerows(data)
    print(len(rows),sum(r['count'] for r in rows))
if __name__=='__main__':main()

"""Launch the separate instrumented endpoint with five matched per-size/hold blocks."""
import argparse,datetime,json,sys
from pathlib import Path
from run_trials import freeze,repo,run_study

p=argparse.ArgumentParser();p.add_argument('--run',action='store_true');a=p.parse_args()
base=repo/'artifacts/extension-2026-12-02'
original=base/'stretch-light-dec02'
dest=base/'stretch-retention-dec02';dest.mkdir(exist_ok=True)
dep=json.loads((original/'deployment.json').read_text());dep.update(study_key=dest.name,base_port=41200)
study=json.loads((original/'study.json').read_text())
for c in study['cases']: c.update(warmup=1000,count=3000)
routed=dict(study,cases=[dict(c,variant='native') for c in study['cases']])
plans=[]
for c,(_,t) in zip(study['cases'],run_study.make_plan(routed,dep),strict=True):
    argv=t['server_argv'];assert argv[-2:]==['--mode','native'] and argv.count('--')==2
    i=len(argv)-1-argv[::-1].index('--')
    assert argv[i+1]==dep['server_root']+'/bench/echo-server'
    argv[i+1]+='-diagnostic';argv.insert(i,'--env=JUNCTION_HOLD_US='+str(c['hold_us']));argv[-1]=c['variant']
    plans.append(t)
for name,v in [('deployment',dep),('study',study),('commands',plans)]:freeze(dest/(name+'.json'),v)
if a.run:
    for c,t in zip(study['cases'],plans,strict=True):
        if datetime.datetime.now(datetime.timezone.utc)>=datetime.datetime.fromisoformat('2026-12-03T02:00:00+00:00'):sys.exit('Junction deadline')
        folder=dest/'runs'/c['id']
        if folder.exists():
            if not run_study.can_resume(folder,c,t):raise ValueError('Incomplete prior attempt: '+str(folder))
            continue
        folder.mkdir(mode=0o700,parents=True)
        run_study.write_json(folder/'case.json',c)
        trial=run_study.Trial(folder,t);trial.save();trial.execute()
        if not run_study.can_resume(folder,c,t):raise ValueError('Invalid local receipt')
        print('Verified',c['id'],flush=True)

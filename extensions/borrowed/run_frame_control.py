"""Freeze and execute the matched per-frame delay control as a separate physical study."""
import argparse,datetime,json,sys
from run_trials import repo,run_study,freeze
p=argparse.ArgumentParser();p.add_argument('--run',action='store_true');a=p.parse_args()
e=repo/'artifacts/extension-2026-12-02';src=e/'stretch-light-dec02';dest=e/'stretch-frame-dec02';dest.mkdir(exist_ok=True)
study=json.loads((src/'study.json').read_text());study['cases']=[c for c in study['cases'] if c['hold_us']==50]
dep=json.loads((src/'deployment.json').read_text());dep.update(study_key=dest.name,base_port=41400)
plans=[]
for c,(_,t) in zip(study['cases'],run_study.make_plan(dict(study,cases=[dict(x,variant='native') for x in study['cases']]),dep),strict=True):
    argv=t['server_argv'];i=len(argv)-1-argv[::-1].index('--')
    assert argv[i+1]==dep['server_root']+'/bench/echo-server' and argv[-2:]==['--mode','native']
    argv[i+1]+='-frame';argv.insert(i,'--env=JUNCTION_HOLD_US=50');argv[-1]=c['variant'];plans.append(t)
for name,body in [('study',study),('deployment',dep),('commands',plans)]:freeze(dest/(name+'.json'),body)
if a.run:
    for c,t in zip(study['cases'],plans,strict=True):
        if datetime.datetime.now(datetime.timezone.utc)>=datetime.datetime.fromisoformat('2026-12-03T02:00:00+00:00'):sys.exit('Junction deadline')
        folder=dest/'runs'/c['id']
        if folder.exists():
            if not run_study.can_resume(folder,c,t):raise ValueError(folder)
        else:
            folder.mkdir(mode=0o700,parents=True);run_study.write_json(folder/'case.json',c)
            trial=run_study.Trial(folder,t);trial.save();trial.execute()
            if not run_study.can_resume(folder,c,t):raise ValueError(folder)
        lines=(folder/'server/server.log').read_text().splitlines()
        if [s for s in lines if s.startswith('FRAME_HOLDS ')]!=['FRAME_HOLDS 15000']:raise ValueError('hold count '+str(folder))
        print('Verified',c['id'],flush=True)

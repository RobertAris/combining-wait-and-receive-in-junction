"""Freeze the borrowed/copy counterbalanced series and drive its matched physical trials."""
import argparse
import datetime
import json
import random
import sys
from pathlib import Path

repo = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(repo / 'benchmark'))
import run_study

def freeze(path, obj):
    data = json.dumps(obj, indent=2)+'\n'
    if path.exists():
        if path.read_text() != data: raise ValueError(f'Frozen input changed: {path}')
    else:
        with path.open('x') as f: f.write(data)

def design(seed):
    rng = random.Random(seed)
    # Four balanced Williams rows, then a uniformly selected fifth permutation.
    order = [[0,1,3,2],[1,2,0,3],[2,3,1,0],[3,0,2,1]]
    cases = []
    treatments = [('native',0),('borrow',0),('native',50),('borrow',50)]
    for size in [64,4096]:
        mapping = list(treatments)
        rng.shuffle(mapping)
        rows = list(order)
        rng.shuffle(rows)
        rows.append(rng.sample(range(4),4))
        for block, row in enumerate(rows,1):
            for position, index in enumerate(row):
                mode,hold = mapping[index]
                cases.append(dict(id=f'b{block}-s{size}-{mode}-h{hold}',block=block,sequence=position,variant=mode,hold_us=hold,registered=64,active=8,size=size,rate=1000,warmup=5000,count=10000))
    # Run each size as a four-arm sub-block, alternating which size runs first.
    cases.sort(key=lambda c:(c['block'],(c['size']==4096) == (c['block']%2==1),c['sequence']))
    return cases

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('study',type=Path)
    p.add_argument('--run',action='store_true')
    p.add_argument('--only',action='append')
    p.add_argument('--base-port',type=int,default=41000)
    a=p.parse_args()
    ops=repo/'artifacts/extension-2026-12-02/operations'
    hosts=json.loads((ops/'current-placement.json').read_text())
    server,client=hosts['server'],hosts['client']
    sched=json.loads((ops/'stretch-scheduler.json').read_text())
    seed=20261202125
    study=dict(schema_version=1,purpose='performance',backend='dpdk',generator='c-poll-v1',seed=seed,cases=design(seed))
    dep=dict(study_key=a.study.name,generator='c-poll-v1',backend='dpdk',server_ssh=server['ssh'],client_ssh=client['ssh'],server_root=server['root'],client_root=client['root'],guest_ip=server['ipv4'],server_config=server['root']+'/directpath-qs.config',iokernel_pid=sched['pid'],client_cpu=8,base_port=a.base_port,drain_seconds=4)
    # Reuse the established controller and its runtime-root selection. Replace its
    # guest mode argument explicitly, then save the full physical argv for each case.
    routed=dict(study,cases=[dict(c,variant='native') for c in study['cases']])
    plans=run_study.make_plan(routed,dep)
    a.study.mkdir(parents=True,exist_ok=True)
    freeze(a.study/'study.json',study)
    freeze(a.study/'deployment.json',dep)
    adapted=[]
    for case,(_,trial) in zip(study['cases'],plans,strict=True):
        argv=trial['server_argv']
        assert argv[-2:]==['--mode','native'] and argv.count('--')==2
        argv[-1]=case['variant']
        split=len(argv)-1-argv[::-1].index('--')
        argv.insert(split,'--env=JUNCTION_HOLD_US='+str(case['hold_us']))
        adapted.append(trial)
    freeze(a.study/'commands.json',adapted)
    if not a.run:return
    if a.only and set(a.only)-{c['id'] for c in study['cases']}:raise ValueError('Unknown case id')
    for case,trial in zip(study['cases'],adapted,strict=True):
        if a.only and case['id'] not in a.only:continue
        if datetime.datetime.now(datetime.timezone.utc)>=datetime.datetime.fromisoformat('2026-12-03T02:00:00+00:00'):raise SystemExit('Junction primary project launch window closed')
        folder=a.study/'runs'/case['id']
        if folder.exists():
            if not run_study.can_resume(folder,case,trial):raise ValueError(f'Incomplete prior attempt in {folder}')
            continue
        folder.mkdir(parents=True,mode=0o700)
        run_study.write_json(folder/'case.json',case)
        runner=run_study.Trial(folder,trial)
        runner.save()
        runner.execute()
        if not run_study.can_resume(folder,case,trial):raise ValueError(f'Local artifact verification failed for {folder}')
        print(f'Verified {case["id"]}',flush=True)

if __name__=='__main__':main()

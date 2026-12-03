"""Check distinct calibration endpoints, physical destination and output layouts without SSH."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

if __name__=='__main__':
    with tempfile.TemporaryDirectory() as tmp:
        d=Path(tmp)
        cfg=dict(study_key='reserve-1250',server_ssh='a@server.invalid',client_ssh='a@client.invalid',
                 server_root='/srv/a',client_root='/srv/b',peer_ip='192.0.2.7',client_cpu=3,worker_cpus=[5,7],
                 port=25410,registered=64,active=8,size=4096,rate=1250,warmup=6250,count=37500,
                 drain_seconds=3,generator='c-poll-v1')
        file=d/'control.json';out=d/'result'
        argv=[sys.executable,str(Path(__file__).with_name('run_peer_control.py')),
              '--config',str(file),'--output',str(out),'--dry-run']
        for gen,name in [('c-poll-v1','fast_client.py'),('python','echo_client.py')]:
            cfg['generator']=gen;file.write_text(json.dumps(cfg))
            r=subprocess.run(argv,capture_output=True,text=True);assert r.returncode==0,r.stderr
            plan=json.loads(r.stdout);s,c=plan['server_argv'],plan['client_argv']
            assert '/srv/a/bench/calibration_peer.py' in s and '/srv/b/bench/'+name in c
            assert s[s.index('--bind')+1]==c[c.index('--host')+1]==cfg['peer_ip']
            assert s[s.index('--worker-cpus')+1]=='5,7'
            assert c[c.index('taskset')+1:c.index('taskset')+3]==['-c','3']
            for opt in ('registered','active','size','warmup','count','port'):
                assert s[s.index('--'+opt)+1]==c[c.index('--'+opt)+1]==str(cfg[opt])
            assert not out.exists()
        for k,bad in [('worker_cpus',[5,5]),('active',65),('peer_ip','invalid'),('study_key','../run'),('generator','x')]:
            original=cfg[k];cfg[k]=bad;file.write_text(json.dumps(cfg));assert subprocess.run(argv,capture_output=True).returncode!=0
            cfg[k]=original
    print('Unprivileged calibration endpoints, matched workload, core placement, safe paths and dry-run passed.')

"""Verify generator identity, workload caps and budgets without opening SSH."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

base=Path(__file__).parent
def plan(out, rate, engine=None):
    argv=[sys.executable,str(base/'plan_study.py'),'--output',str(out),'--purpose','development',
          '--backend','tap','--registered','64','--active','8','--rate64',str(rate),'--rate4096',str(rate),
          '--warmup-seconds','5','--measure-seconds','30','--seed','9','--reps','1']
    if engine:argv+=['--generator',engine]
    return subprocess.run(argv,capture_output=True)

if __name__=='__main__':
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp); hi=root/'high'
        assert plan(root/'bad',125000).returncode!=0
        assert plan(root/'over',135000,'c-poll-v1').returncode!=0
        assert plan(hi,125000,'c-poll-v1').returncode==0
        assert plan(root/'legacy',1000).returncode==0
        config=dict(study_key='dry',backend='tap',server_ssh='x@one.invalid',client_ssh='x@two.invalid',
                    server_root='/srv/one',client_root='/srv/two',guest_ip='192.0.2.1',server_config='/srv/one/runtime.config',
                    iokernel_pid=528,client_cpu=4,base_port=23000,drain_seconds=3)
        deploy=root/'deploy.json';deploy.write_text(json.dumps(config))
        def run(study):
            return subprocess.run([sys.executable,str(base/'run_study.py'),str(study),'--dry-run','--deployment',str(deploy)],capture_output=True)
        for path,expected in [(hi,'fast_client.py'),(root/'legacy','echo_client.py')]:
            result=run(path)
            assert result.returncode==0,result.stderr
            rows=json.loads(result.stdout)
            assert all('/srv/two/bench/'+expected in row['client_argv'] for row in rows)
            assert len(rows)==6 and not (path/'runs').exists()
        study=json.loads((hi/'study.json').read_text())
        assert study['generator']=='c-poll-v1'
        for value in ['unknown','python']:
            study['generator']=value
            (hi/'study.json').write_text(json.dumps(study))
            assert run(hi).returncode!=0
        study['generator']='c-poll-v1'
        study['cases'][0]['count']=4_000_001
        (hi/'study.json').write_text(json.dumps(study))
        assert run(hi).returncode!=0
    print('Compiled 125k x 35s and unchanged legacy planning, executable placement and invalid engine/caps passed.')

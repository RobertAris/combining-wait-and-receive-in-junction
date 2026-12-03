"""Collect scoped stock-RSS and exact-match queue placement evidence."""
import contextlib
import json
import subprocess
import time
import uuid
from pathlib import Path
from primary_campaign import existing_case
from remote_trial import check_live,dump,get,put,raw,server,service,ssh,svcroot
from stack_period import period,policy
PORT=43081
def call(args,log):
    cmd=['sudo','-n','python3','-I',svcroot+'/queue_policy.py',*args]
    p=subprocess.run(ssh(server,cmd),capture_output=True,timeout=100)
    log.with_suffix('.stderr').write_bytes(p.stderr)
    log.write_bytes(p.stdout)
    if p.returncode:raise RuntimeError('queue policy command failed '+str(log))
    return json.loads(p.stdout)
@contextlib.contextmanager
def place(mode,folder):
    if mode=='rss':yield;return
    token=uuid.uuid4().hex[:12];rd='/run/junction-burst-queue-329924/'+token+'.json'
    dump(folder/'token.json',dict(token=token,remote=rd))
    try:
        result=call(['apply',token],folder/'apply.json')
        if not result['installed_digest'] or result['complete']:raise ValueError('flow installation mismatch')
        yield
    finally:
        present=subprocess.run(ssh(server,['sudo','-n','test','-f',rd]),timeout=10)
        if present.returncode==0:
            try:
                restored=call(['restore',token],folder/'restore.json')
                if not restored['complete']:raise ValueError('flow recovery pending')
            finally:
                (folder/'journal.json').write_text(get(server,['sudo','-n','cat',rd],timeout=40))
        elif present.returncode!=1:raise ValueError('flow journal ownership unknown')
def run():
    check_live();out=raw/'irq-placement';out.mkdir(exist_ok=True)
    put(server,Path(__file__).with_name('queue_policy.py'),svcroot+'/queue_policy.py')
    f=json.loads((raw/'freeze.json').read_text());records=[]
    for b in range(1,4):
        for mode in (['rss','flow'] if b%2 else ['flow','rss']):
            doc=out/f'{mode}-b{b}.json'
            if doc.exists():records+=json.loads(doc.read_text());continue
            ep=f'irq-{mode}-b{b}-'+str(time.time_ns())[-9:];d=out/ep;d.mkdir()
            cases=[]
            with period('linux'),policy(f['moderation'],f['busy']),place(mode,d),service('linux',ep,PORT):
                for gap in ([250,1000] if b%2 else [1000,250]):
                    call(['observe'],d/f'before-{gap}.json')
                    j=existing_case(f'{ep}-g{gap}','linux',ep,PORT,b,gap,100,400,69400+b+(gap==1000)*100)
                    call(['observe'],d/f'after-{gap}.json')
                    if not j.get('raw_complete'):raise RuntimeError('incomplete workload '+ep)
                    cases.append(dict(trial=j,mode=mode,folder=str(d.relative_to(raw))))
            dump(doc,cases);records+=cases
    dump(out/'manifest.json',records)
if __name__=='__main__':run()

"""Capture independent same-host TCP intervals without cross-host clock subtraction."""
import concurrent.futures
import contextlib
import json
import subprocess
import time
from pathlib import Path
from capacity_trial import fetch
from primary_campaign import existing_case
from remote_trial import check_live, client, clroot, dump, get, put, raw, server, service, sha, ssh, svcroot
from stack_period import period,policy

@contextlib.contextmanager
def capturing(h,role,id,folder,dispatch=False):
    root=h['root']+'/followup';rd=root+'/captures/'+id
    with (folder/(role+'-launch.log')).open('x') as log:
        p=subprocess.Popen(ssh(h,['taskset','-c','0','python3',root+('/capture_dispatch.py' if dispatch else '/capture_epoch.py'),role,id]),stdout=log,stderr=subprocess.STDOUT)
        try:
            end=time.monotonic()+7
            while time.monotonic()<end:
                if p.poll() is not None:raise RuntimeError('capture exited before readiness '+str(rd))
                q=subprocess.run(ssh(h,['test','-s',rd+'/ready.json']),timeout=3)
                if q.returncode==0:break
                time.sleep(.15)
            else:raise TimeoutError('capture readiness '+rd)
            yield
        finally:
            code=p.wait(timeout=62 if dispatch else 32)
            for fn in ['receipt.json','tcpdump.log']:
                (folder/(role+'-'+fn)).write_text(get(h,['cat',rd+'/'+fn]))
            receipt=json.loads((folder/(role+'-receipt.json')).read_text())
            if code or receipt['ident']!=id or receipt['boot']!=h['boot']:raise RuntimeError('capture failed '+rd)
            digest=fetch(h,rd+'/data.pcap',folder/(role+'.pcap'))
            if digest!=receipt['sha256']:raise ValueError('capture digest')
def run():
    check_live();out=raw/'wire';out.mkdir(exist_ok=True);freeze=json.loads((raw/'freeze.json').read_text())
    for role,h in [('server',server),('client',client)]:
        put(h,Path(__file__).with_name('capture_epoch.py'),h['root']+'/followup/capture_epoch.py')
    for b in range(1,5):
        for stack in (['linux','junction'] if b%2 else ['junction','linux']):
            ep=f'wire-{stack}-b{b}-'+str(time.time_ns())[-8:]
            with period(stack),(policy(freeze['moderation'],freeze['busy']) if stack=='linux' else contextlib.nullcontext()),service(stack,ep,43091):
                for gap in ([250,1000] if b%2 else [1000,250]):
                    tag=f'wire-{stack}-b{b}-g{gap}';folder=out/tag;folder.mkdir(exist_ok=True)
                    if (folder/'trial.json').exists():continue
                    id=tag+'-'+str(time.time_ns())[-8:]
                    with contextlib.ExitStack() as ctx:
                        if b<=3:
                            for h,role in ([(server,'server'),(client,'client')] if stack=='linux' else [(client,'client')]):
                                ctx.enter_context(capturing(h,role,id,folder))
                        j=existing_case(id,stack,ep,43091,b,gap,100,200,69100+b+(100 if gap==1000 else 0))
                    dump(folder/'trial.json',j)
                    if not j.get('raw_complete') or j['exit']!=0:
                        raise ValueError('incomplete diagnostic trial; retain record '+id)
                    print(id,flush=True)
if __name__=='__main__':run()

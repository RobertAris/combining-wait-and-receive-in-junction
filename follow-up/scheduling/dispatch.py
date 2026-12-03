"""Matched same-host packet/dispatch and CPU-accounting diagnostics at one operating point."""
import contextlib
import csv
import json
import subprocess
import re
import tarfile
import tempfile
import sys
import time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'burst'))
from capacity_campaign import enroll,summarize
from capacity_trial import case
from remote_trial import raw,server,client,svcroot,check_live,put,get,ssh,sha,dump,capture_role
from wire_campaign import capturing
from occupancy import reduce
from packet_timing import analyze as packet_rows
from stage_secondary import derive
from summary_tables import scheduler_proof

def stage(source,target,replacements):
    def generate(path):
        text=source.read_text()
        for before,after in replacements:
            if text.count(before)!=1:raise ValueError('unexpected generator input '+before)
            text=text.replace(before,after)
        path.write_text(text)
    derive(target,generate)
@contextlib.contextmanager
def observer(folder,identities,bg):
    identity,=identities;name=folder.name;ep=Path(identity['epoch']).name
    w=raw/'dispatch'/name;w.mkdir(parents=True,exist_ok=False)
    rd=svcroot+'/dispatch/'+name;wire='wire-'+name
    cmd=['sudo','-n','taskset','-c','0','python3',svcroot+'/observe_host.py',ep,name,'--token',json.loads((raw/identity['epoch']/'verified-server.json').read_text())['launch_token']]+(['--worker'] if bg else [])
    with contextlib.ExitStack() as stack:
        for h,role in [(client,'client'),(server,'server')]:stack.enter_context(capturing(h,role,wire,w,dispatch=True))
        with (w/'supervisor.log').open('x') as log:
            proc=subprocess.Popen(ssh(server,cmd),stdout=log,stderr=subprocess.STDOUT)
            try:
                end=time.monotonic()+7
                while proc.poll() is None and time.monotonic()<end:
                    if subprocess.run(ssh(server,['sudo','-n','test','-s',rd+'/ready.json']),timeout=3).returncode==0:break
                    time.sleep(.08)
                else:raise ValueError('perf startup '+name)
                yield
            finally:
                rc=proc.wait(timeout=63)
                capture_role(server,rd,w/'host.tar.gz')
                dump(w/'host-exit.json',dict(exit=rc))
                if rc==0:
                    of=svcroot+'/occupancy/'+name+'.jsonl'
                    with (w/'occupancy.jsonl').open('xb') as out:subprocess.run(ssh(server,['sudo','-n','cat',of]),stdout=out,check=True,timeout=25)
                    if get(server,['sudo','-n','sha256sum',of]).split()[0]!=sha(w/'occupancy.jsonl'):raise ValueError('occupancy transfer')
                else:raise ValueError('observe host failed '+name)
def run():
    check_live();base=Path(__file__).resolve();out=raw/'dispatch';out.mkdir(exist_ok=True)
    cap=out/'capture_dispatch.py';bg=out/'background_dispatch.py'
    stage(base.parents[1]/'burst/capture_epoch.py',cap,[("'20s'","'45s'"),("'120000'","'480000'"),('time.monotonic()+27','time.monotonic()+52')])
    stage(base.parents[1]/'burst/background.py',bg,[('observed=dict(elf_sha256=digest','observed=dict(start_ticks=(proc/"stat").read_text().rsplit(")",1)[1].split()[19],elf_sha256=digest')])
    for h in [server,client]:put(h,cap,h['root']+'/followup/'+cap.name)
    for p in [bg,base.with_name('observe_host.py'),base.parents[1]/'burst/occupancy.py']:put(server,p,svcroot+'/'+p.name)
    f=json.loads((raw/'freeze.json').read_text());records=[]
    for b in range(1,4):
        for pol in (['other','rr'] if b%2 else ['rr','other']):
            ep=f'dsp-{pol}-b{b}-'+str(time.time_ns())[-9:]
            with enroll('linux',ep,[43091],1,f,linux_scheduler=pol) as epochs:
                for role in (['shared','isolated'] if b%2 else ['isolated','shared']):
                    name=f'dsp-{pol}-b{b}-{role}';d=raw/'capacity'/name
                    if not d.exists():case(name,role,[43091],4000,'sync',75400+b,10,observer=observer,dispatch_worker=role=='shared')
                    q=summarize(d);a=json.loads((d/'analysis.json').read_text());w=out/name
                    window=a['common_server_window_ns']
                    data=reduce(w/'occupancy.jsonl',*window);dump(w/'occupancy-summary.json',data)
                    if data['status']!='ok' or data['window_coverage']<.97:raise ValueError('occupancy coverage '+name)
                    with tarfile.open(w/'host.tar.gz') as t:
                        start=json.load(t.extractfile('./ready.json'))['monotonic_ns']
                        end=json.load(t.extractfile('./trace-end.json'))['monotonic_ns']
                        if not start<window[0]<window[1]<end:raise ValueError('perf does not bracket service '+name)
                    for endpoint in ['client','server']:
                        cap=w/(endpoint+'.pcap');pkt=w/(endpoint+'-packets.csv');rcpt=json.loads((w/(endpoint+'-receipt.json')).read_text())
                        if rcpt['sha256']!=sha(cap) or not re.search(r'(?m)^0 packets? dropped by kernel$',(w/(endpoint+'-tcpdump.log')).read_text()):raise ValueError('endpoint integrity')
                        with tempfile.TemporaryDirectory() as tmp:
                            regenerated=Path(tmp)/'packets.csv'
                            packet_rows(str(cap),str(d/'0.csv'),str(regenerated))
                            if pkt.exists() and sha(pkt)!=sha(regenerated):raise ValueError('packet replay mismatch')
                            if not pkt.exists():pkt.write_bytes(regenerated.read_bytes())
                    records.append(dict(case=name,policy=pol,role=role,block=b,gate=q['pass_all'],window=window,occupancy_coverage=data['window_coverage']))
                    dump(out/'progress.json',records);print(name,q['pass_all'],flush=True)
    for row in records:
        row['scheduling_verified'],row['invalid_epochs']=scheduler_proof(raw/'capacity'/row['case'],row['policy'])
    dump(out/'manifest.json',records)
if __name__=='__main__':run()

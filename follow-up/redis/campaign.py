"""Repeat the co-tenant operating point on independent Redis processes."""
import argparse
import contextlib
import json
import subprocess
import sys
import time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'burst'))
from capacity_campaign import summarize,go
from capacity_trial import case
from remote_trial import raw,check_live,server,client,clroot,svcroot,get,ssh,sha,dump,capture_role
from stack_period import period,policy
PROBE="""import json,socket,sys
port=int(sys.argv[1]);assert 44000<=port<47000
with socket.create_connection(('10.10.1.1',port),3) as s:
 s.settimeout(3)
 f=s.makefile('rb',buffering=4096)
 s.sendall(b'*1\\r\\n$4\\r\\nPING\\r\\n');assert f.readline()==b'+PONG\\r\\n'
 s.sendall(b'*1\\r\\n$4\\r\\nINFO\\r\\n');length=f.readline();assert length.startswith(b'$')
 n=int(length[1:]);assert 0<n<100000
 body=f.read(n);assert len(body)==n and f.read(2)==b'\\r\\n'
 print(json.dumps(dict(x.split(':',1) for x in body.decode('ascii').splitlines() if ':' in x and not x.startswith('#'))))
"""
def info(port):return json.loads(get(client,['python3','-c',PROBE,str(port)],timeout=8))
@contextlib.contextmanager
def receiver(port,ep,cpu,threads):
    dest=raw/'redis-services'/ep;dest.mkdir(parents=True)
    rd=svcroot+'/redis-epochs/'+ep
    argv=['python3',svcroot+'/host_redis.py',ep,str(port),'480',str(cpu),'--threads',str(threads)]
    dump(dest/'command.json',argv);seen=False
    with (dest/'supervisor.log').open('x') as log:
        proc=subprocess.Popen(ssh(server,argv),stdout=log,stderr=subprocess.STDOUT)
        try:
            deadline=time.monotonic()+20
            while proc.poll() is None and time.monotonic()<deadline:
                try:
                    state=json.loads(get(server,['cat',rd+'/state.json'],timeout=4))
                except (subprocess.SubprocessError,ValueError):state={}
                if state.get('phase')=='ready':break
                time.sleep(.15)
            else:raise RuntimeError('Redis not ready '+ep)
            if state['epoch']!=ep or state['settings']['port']!=port or state['host']['boot_id']!=server['boot']:
                raise ValueError('server identity '+ep)
            obs=info(port)
            if int(obs['process_id'])!=state['pid'] or int(obs['tcp_port'])!=port or not obs['redis_version'].startswith('7.'):raise ValueError('external Redis identity')
            dump(dest/'info-start.json',obs);dump(dest/'verified-server.json',dict(pid=state['pid'],port=port,instance=ep,stack='linux',cpu=cpu,threads=threads,state=state))
            seen=True;yield dest
        finally:
            try:
                if seen:dump(dest/'info-end.json',info(port))
            finally:
                # Unique new epoch directory; bind the stop to the exact boot and owner.
                stop="""from pathlib import Path
import json,sys
rd=Path(sys.argv[1])
assert Path('/proc/sys/kernel/random/boot_id').read_text().strip()==sys.argv[2]
s=json.loads((rd/'state.json').read_text());assert s['epoch']==rd.name and s['settings']['port']==int(sys.argv[3])
(rd/'stop').touch(exist_ok=True)
"""
                if proc.poll() is None:get(server,['python3','-c',stop,rd,server['boot'],str(port)],timeout=6)
                rc=proc.wait(timeout=22);capture_role(server,rd,dest/'host.tar.gz')
                receipt=json.loads(get(server,['cat',rd+'/receipt.json']))
                dump(dest/'receipt.json',receipt);dump(dest/'controller-end.json',dict(exit=rc,ready=seen,issues=receipt['errors']))
                if rc or receipt['errors'] or receipt['reason']!='requested':raise ValueError('Redis supervisor verification '+ep)
def run():
    check_live();f=json.loads((raw/'freeze.json').read_text());out=raw/'redis-runs';out.mkdir(exist_ok=True);records=[]
    for shape,count in [('one',1),('four-sync',4)]:
        ports=list(range(44611,44611+count));br=json.loads((raw/'capacity'/(shape+'-bracket.json')).read_text())
        candidate=br['low'] or br['high'] or 1000
        def dedicated(seed,b):
            with period('linux'):go(f'redis-{shape}-ded-b{b}','dedicated',[],0,'sync',seed,12)
        for b in range(-1,6):
            ref=b<=0;block=(b+2) if ref else b;seed=(70500+block if ref else 70600+b)
            if not ref and b%2:dedicated(seed,b)
            ep=f'redis-{shape}-'+('ref' if ref else 'held')+f'-b{block}-'+str(time.time_ns())[-9:]
            with period('linux'),policy(f['moderation'],f['busy']),contextlib.ExitStack() as x:
                epochs=[x.enter_context(receiver(p,ep+f'-i{i}',4+i if ref else 4,4 if ref else 1)) for i,p in enumerate(ports)]
                levels=[('reserve',math_ceil_multiple(1.25*max(4000,candidate),count))] if ref else [('quiet',4000),('candidate',candidate)]
                for level,total in (levels if block%2 else levels[::-1]):
                    roles=['isolated'] if ref else (['isolated','shared'] if (block+(level=='candidate'))%2 else ['shared','isolated'])
                    for role in roles:
                        name=f'redis-{shape}-{level}-b{block}-{role}';d=raw/'capacity'/name
                        if not d.exists():
                            before=[info(p) for p in ports]
                            case(name,role,ports,total//count,'sync',seed,6 if ref else 12,epochs=epochs,group_program='redis_group.py')
                            after=[info(p) for p in ports]
                            counts=[{k:int(end[k])-int(start[k]) for k in ('keyspace_hits','keyspace_misses','evicted_keys')} for start,end in zip(before,after,strict=True)]
                            dump(d/'info-deltas.json',dict(before=before,after=after,counts=counts))
                        q=summarize(d)
                        counts=json.loads((d/'info-deltas.json').read_text())['counts']
                        valid=all(c==dict(keyspace_hits=row['n'],keyspace_misses=0,evicted_keys=0) for c,row in zip(counts,q['per_service'],strict=True))
                        records.append(dict(name=name,shape=shape,block=block,level=level,role=role,total=total,counters_verified=valid))
                        dump(out/'progress.json',records);print(name,valid,q['pass_all'],flush=True)
            if not ref and not b%2:dedicated(seed,b)
    dump(out/'manifest.json',records)
def math_ceil_multiple(n,c):return -int(-n//c)*c
if __name__=='__main__':run()

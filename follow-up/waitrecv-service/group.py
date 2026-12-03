"""Start pinned client shards together and preserve raw completions and server counters."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

BOOT='02ba7db3-2e78-4005-91de-e9711f73217c'
LAST_LAUNCH=1796300100
STOP=1796301000
def digest(path):
    with path.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()

def exchange(ip,port,commands,stats=False):
    with socket.create_connection((ip,port),timeout=6) as s,s.makefile('rb') as f:
        s.settimeout(6)
        if stats:
            s.sendall(b'stats\r\n');out={}
            for _ in range(1500):
                line=f.readline(8192)
                if line==b'END\r\n':return out
                if not line.startswith(b'STAT ') or not line.endswith(b'\r\n'):raise ValueError('invalid stats response')
                _,k,val=line[:-2].decode('ascii').split(' ',2);out[k]=val
            raise ValueError('incomplete stats')
        for chunk in commands:
            s.sendall(b''.join(chunk))
            for _ in chunk:
                if f.readline(1024)!=b'STORED\r\n':raise ValueError('prefill SET failed')
def fill(ip,port):
    commands=[f'set k{i:019d} 0 0 2\r\n{i%256:02x}\r\n'.encode() for i in range(4096)]
    exchange(ip,port,(commands[i:i+32] for i in range(0,len(commands),32)))
def main():
    p=argparse.ArgumentParser();p.add_argument('plan',type=Path);p.add_argument('directory',type=Path)
    p.add_argument('binary',type=Path);p.add_argument('ip');p.add_argument('port',type=int)
    p.add_argument('--cpus',required=True);p.add_argument('--vm',action='store_true');p.add_argument('--diagnostic',action='store_true')
    a=p.parse_args();cpus=list(map(int,a.cpus.split(',')));argsfile=a.plan/'schedule.json'
    plan=json.loads(argsfile.read_text());shards=len(plan['files'])
    if len(set(cpus))!=shards or len(cpus)!=shards or not set(cpus)<=os.sched_getaffinity(0):raise ValueError('CPU layout')
    if a.vm:
        if a.ip!='127.0.0.1':raise ValueError('functional mode needs loopback')
    elif (Path('/proc/sys/kernel/random/boot_id').read_text().strip()!=BOOT or a.ip!='10.10.1.1' or a.port!=44251
          or not set(cpus)<=set(range(4,16)) or time.time()>=LAST_LAUNCH or time.time()+80>=STOP):
        raise ValueError('unexpected physical client, placement or launch time')
    a.directory.mkdir(mode=0o700,exist_ok=False)
    source_sha=digest(a.binary)
    rec=dict(plan_sha256=digest(argsfile),binary_sha256=source_sha,schedule_sha256=plan['schedule_sha256'],cpus=cpus,
             boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),vm=a.vm,diagnostic=a.diagnostic,
             service=[a.ip,a.port],command=sys.argv,started=time.time(),shards=[])
    target=a.directory/'group.json'
    def save():
        tmp=target.with_suffix('.tmp');tmp.write_text(json.dumps(rec,indent=2)+'\n');tmp.replace(target)
    processes=[];logs=[]
    def halted(*ignored):raise InterruptedError('group stopped')
    for sig in (signal.SIGTERM,signal.SIGHUP):signal.signal(sig,halted)
    try:
        rec['prewarm']=exchange(a.ip,a.port,None,True);fill(a.ip,a.port)
        rec['before']=exchange(a.ip,a.port,None,True)
        if int(rec['before']['cmd_set'])-int(rec['prewarm']['cmd_set'])!=4096:raise ValueError('external warmup count')
        for n,cpu in enumerate(cpus):
            name=f'shard-{n}.bin';planfile=a.plan/name
            if digest(planfile)!=plan['files'][name]:raise ValueError('plan bytes changed')
            result=a.directory/f'result-{n}.bin';ready=a.directory/f'ready-{n}'
            args=['taskset','-c',str(cpu),str(a.binary),a.ip,str(a.port),str(planfile),str(result),str(ready),str(a.directory/'START')]
            log=(a.directory/f'shard-{n}.log').open('xb');logs.append(log)
            if not a.vm and time.time()>=LAST_LAUNCH:raise ValueError('physical launch cutoff')
            proc=subprocess.Popen(args,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
            processes.append(proc);rec['shards'].append(dict(shard=n,pid=proc.pid,cpu=cpu,argv=args))
        deadline=time.monotonic()+30
        while True:
            if any(c.poll() is not None for c in processes):raise RuntimeError('client exited while connecting')
            if all((a.directory/f'ready-{n}').is_file() for n in range(shards)):break
            if time.monotonic()>deadline:raise TimeoutError('connections were not ready')
            time.sleep(.01)
        for n,(proc,cpu) in enumerate(zip(processes,cpus,strict=True)):
            path=Path('/proc')/str(proc.pid)
            reported_pid=int((a.directory/f'ready-{n}').read_text().strip())
            affinity=sorted(os.sched_getaffinity(proc.pid))
            actual=os.readlink(path/'exe')
            exact=os.path.samefile(a.binary,path/'exe')
            rec['shards'][n].update(reported_pid=reported_pid,affinity=affinity,observed_exe=actual,exact_elf=exact)
            if not exact and a.vm:
                # Translated VM processes expose Rosetta as the /proc executable.
                matches=[line for line in (path/'maps').read_text().splitlines() if line.split(None,5)[-1]==str(a.binary)]
                rec['shards'][n]['mapped_client']=matches
                exact=Path(actual).name=='rosetta' and bool(matches)
            if reported_pid!=proc.pid or affinity!=[cpu] or not exact:
                raise ValueError(f'client identity or CPU mismatch: pid {reported_pid}/{proc.pid}, affinity {affinity}/{cpu}, exe {actual}, requested {a.binary}')
            rec['shards'][n]['start_ticks']=int((path/'stat').read_text().rsplit(')',1)[1].split()[19])
            if a.diagnostic:
                sockets={}
                for f in (path/'fd').iterdir():
                    t=os.readlink(f)
                    if t.startswith('socket:['):sockets[f.name]=int(t[8:-1])
                rec['shards'][n]['sockets']=sockets
        if a.diagnostic:rec['tcp_before']=Path('/proc/net/tcp').read_text()
        rec['connection_observations']=[]
        # Every newly established connection must have reached the cache before the start.
        import struct
        total=struct.unpack_from('<8sIIIIQ',(a.plan/'shard-0.bin').open('rb').read(32))[3]
        until=time.monotonic()+4
        while True:
            rec['ready_stats']=exchange(a.ip,a.port,None,True)
            rec['connection_observations'].append(int(rec['ready_stats']['curr_connections']))
            if int(rec['ready_stats']['curr_connections'])-int(rec['before']['curr_connections'])==total:break
            if time.monotonic()>until:break
            time.sleep(.05)
        if int(rec['ready_stats']['curr_connections'])-int(rec['before']['curr_connections'])!=total:
            raise ValueError('server connection count differs from established plan')
        start=time.clock_gettime_ns(time.CLOCK_MONOTONIC)+700_000_000;rec['start_ns']=start;save()
        if not a.vm and (time.time()>=LAST_LAUNCH or time.time()+20>=STOP):raise ValueError('physical start cutoff')
        tmp=a.directory/'START.tmp';tmp.write_text(str(start)+'\n');tmp.rename(a.directory/'START')
        deadline=time.monotonic()+45
        for row,c in zip(rec['shards'],processes,strict=True):
            row['exit']=c.wait(timeout=max(.01,deadline-time.monotonic()))
            result=a.directory/f"result-{row['shard']}.bin"
            if result.exists():row['result_sha256']=digest(result)
        rec['after']=exchange(a.ip,a.port,None,True)
        rec['complete']=all(r['exit']==0 and 'result_sha256' in r for r in rec['shards'])
    except BaseException as exc:
        rec['error']=repr(exc);raise
    finally:
        for c in processes:
            if c.poll() is None:
                try:os.killpg(c.pid,signal.SIGTERM)
                except ProcessLookupError:pass
        for c in processes:
            try:c.wait(timeout=2)
            except subprocess.TimeoutExpired:
                os.killpg(c.pid,signal.SIGKILL);c.wait()
        for log in logs:log.close()
        rec['ended']=time.time();save()
    return 0 if rec['complete'] else 1
if __name__=='__main__':sys.exit(main())

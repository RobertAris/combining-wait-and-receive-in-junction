"""Measure four independently identified Junction cache processes on one IAS allocation."""
import argparse
import contextlib
import csv
import hashlib
import json
import math
import subprocess
import sys
import time
import uuid
from pathlib import Path
from campaign import (OUT, case, check_live, dump, get, guest, metric, period, raw, read, reduce_trial,
                      server, sha, ssh, summarize, svcroot, table, thresholds, verified_guest, while_serving)
from remote_trial import capture_role, client, put, stats

HERE=Path(__file__).resolve().parent
FOUR=raw/'four-services'
PORTS=list(range(44801,44805))
BUILD="""import hashlib,json,os,subprocess,sys,tempfile
from pathlib import Path
root=Path(sys.argv[1]);assert Path('/proc/sys/kernel/random/boot_id').read_text().strip()==sys.argv[2]
def sha(p):return hashlib.sha256(p.read_bytes()).hexdigest()
src=root/'four_cache.c';exe=root/'four_cache';cache=root/'service-bin/usr/bin/memcached'
with tempfile.TemporaryDirectory(dir=root) as stage:
 p=Path(stage)/exe.name
 cmd=['cc','-fPIE','-pie','-std=c11','-O2','-Wall','-Wextra','-Werror',str(src),'-o',str(p)]
 subprocess.run(cmd,check=True)
 try:os.link(p,exe)
 except FileExistsError:assert sha(exe)==sha(p)
 headers={str(f):subprocess.check_output(['readelf','-h',f],text=True) for f in (exe,cache)}
 assert all(any('DYN' in l for l in h.splitlines() if 'Type:' in l) for h in headers.values())
 print(json.dumps(dict(boot=sys.argv[2],source=sha(src),elf=sha(exe),cache=sha(cache),headers=headers,argv=cmd,compiler=subprocess.check_output(['cc','--version'],text=True))))
"""
WITNESS=r"""import contextlib,json,socket,sys
key=('junction-shards-'+sys.argv[1]).encode('ascii')
with contextlib.ExitStack() as es:
 files=[];values=[];result=[]
 for i in range(4):
  s=es.enter_context(socket.create_connection(('10.10.1.1',44801+i),3));s.settimeout(3)
  f=es.enter_context(s.makefile('rwb',buffering=0));files.append(f)
  value=key+b'-'+str(i).encode();values.append(value)
  f.write(b'set '+key+b' 0 0 '+str(len(value)).encode()+b'\r\n'+value+b'\r\n')
  assert f.readline()==b'STORED\r\n'
 for i,(f,v) in enumerate(zip(files,values)):
  for j in range(i+1):
   f.write(b'get '+key+b'\r\n')
   assert f.readline()==b'VALUE '+key+b' 0 '+str(len(v)).encode()+b'\r\n'
   assert f.readline()==v+b'\r\n' and f.readline()==b'END\r\n'
  result.append(dict(port=44801+i,key=key.decode(),value=v.decode(),hits=i+1))
 print(json.dumps(result))
"""
STOP="""import json,os,sys
from pathlib import Path
p=Path(sys.argv[1]);data=json.loads((p/'launch.json').read_text())
assert data['token']==sys.argv[2] and data['epoch']==p.name and data['boot']==Path('/proc/sys/kernel/random/boot_id').read_text().strip()==sys.argv[3]
(p/'STOP').touch(mode=0o600,exist_ok=False)
"""

def stage():
    check_live();FOUR.mkdir(exist_ok=True)
    for name in ('host_four.py','four_cache.c'):put(server,HERE/name,svcroot+'/'+name)
    rec=json.loads(get(server,['python3','-c',BUILD,svcroot,server['boot']],timeout=40))
    if rec['source']!=sha(HERE/'four_cache.c'):raise ValueError('source changed during stage')
    pins=read(raw/'server-software.json')
    if rec['cache']!=pins[svcroot+'/service-bin/usr/bin/memcached']:raise ValueError('Memcached pin')
    with (FOUR/'four_cache').open('wb') as f:subprocess.run(ssh(server,['cat',svcroot+'/four_cache']),check=True,stdout=f,timeout=20)
    if rec['elf']!=sha(FOUR/'four_cache'):raise ValueError('launcher download')
    dump(FOUR/'four-software.json',{svcroot+'/four_cache':rec['elf']})
    put(server,FOUR/'four-software.json',svcroot+'/four-software.json')
    rec['supervisor']=sha(HERE/'host_four.py');dump(FOUR/'stage.json',rec)

def count(before,after,n):
    return (int(after['get_hits'])-int(before['get_hits'])==n and int(after['cmd_get'])-int(before['cmd_get'])==n
            and all(int(after[k])==int(before[k]) for k in ('get_misses','evictions')) and after['pid']==before['pid'])

@contextlib.contextmanager
def receiver(epoch):
    dest=FOUR/epoch;dest.mkdir()
    remote=svcroot+'/four/'+epoch;token=uuid.uuid4().hex
    argv=['sudo','-n','taskset','-c','0','python3',svcroot+'/host_four.py',epoch,'550',token]
    dump(dest/'cmd.json',argv)
    def load(name):return json.loads(get(server,['sudo','-n','cat',remote+'/'+name],timeout=6))
    with (dest/'supervisor.log').open('x') as log:
        proc=subprocess.Popen(ssh(server,argv),stdin=subprocess.PIPE,stdout=log,stderr=subprocess.STDOUT)
        try:
            deadline=time.monotonic()+38
            while proc.poll() is None and time.monotonic()<deadline:
                try:state=load('state.json')
                except (ValueError,subprocess.CalledProcessError):state={}
                if state.get('phase')=='ready':break
                time.sleep(.2)
            else:raise RuntimeError('four-cache admission '+epoch)
            if state['epoch']!=epoch or state['boot']!=server['boot'] or state['token']!=token:raise ValueError('wrong parent epoch')
            dump(dest/'ready.json',state);paths=[];before=[];identities=[]
            for port in PORTS:
                sc=state['children'][str(port)];st=stats(port);settings=stats(port,True)
                pid=int(st['pid'])
                if pid!=sc['guest_pid'] or int(settings['tcpport'])!=port or int(settings['num_threads'])!=1 or st['version']!='1.6.24':raise ValueError('external guest identity')
                d=dest/str(port);d.mkdir();paths.append(d);before.append(st);identities.append(pid)
                dump(d/'settings.json',settings)
                dump(d/'verified-server.json',dict(port=port,pid=pid,instance=epoch,stack='junction',threads=1,
                     epoch=epoch,token=token,host_pid=state['pid'],server_elf_sha256=sc['maps']['memcached']['sha256'],
                     libevent_sha256=sc['maps']['libevent']['sha256']))
            if len(set(identities))!=4:raise ValueError('duplicate cache process')
            witness=json.loads(get(client,['python3','-c',WITNESS,token],timeout=10))
            after=[stats(p) for p in PORTS]
            if len({r['value'] for r in witness})!=4 or not all(count(a,b,i+1) for i,(a,b) in enumerate(zip(before,after,strict=True))):raise ValueError('cache isolation')
            dump(dest/'isolation.json',dict(before=before,after=after,witness=witness))
            yield paths
        finally:
            try:
                if proc.poll() is None:get(server,['sudo','-n','python3','-c',STOP,remote,token,server['boot']],timeout=6)
            finally:
                try:rc=proc.wait(timeout=20)
                finally:proc.stdin.close()
                dump(dest/'exit.json',dict(exit=rc))
                if subprocess.run(ssh(server,['sudo','-n','test','-d',remote]),timeout=5).returncode==0:
                    capture_role(server,remote,dest/'host.tar.gz');final=load('receipt.json');dump(dest/'final.json',final)
                    if rc or not final['ok'] or final['reason']!='requested':raise RuntimeError('four-process final verification '+epoch)
                else:raise RuntimeError('four-process admission before remote evidence folder')

def trial(name,rate,phase,seed,seconds,paths,shared=False):
    before=[stats(p) for p in PORTS]
    directory=case(name,'isolated',PORTS,rate,phase,seed,seconds,epochs=paths,observer=while_serving if shared else None)
    after=[stats(p) for p in PORTS];q=summarize(directory)
    dump(directory/'stat-counts.json',dict(before=before,after=after))
    if not all(count(a,b,s['n']) for a,b,s in zip(before,after,q['per_service'],strict=True)):raise ValueError('case hit counters')
    return directory

def run(action,attempt):
    check_live();records=[]
    if action=='held' and not (FOUR/('smoke-'+attempt+'.json')).exists():raise ValueError('first verify admission and simultaneous work')
    with period('junction'):
        if action=='smoke':
            with receiver('four-smoke-'+attempt) as paths:
                d=trial('ias4-smoke-'+attempt,1000,'sync',75701,36,paths,True)
                window=read(d/'analysis.json')['common_server_window_ns'];g=verified_guest(d.name)
                if not window or not window[0]<g['host_start_ns']<g['host_end_ns']<window[1]:raise ValueError('smoke overlap failed')
            dump(FOUR/('smoke-'+attempt+'.json'),dict(guest=g,window=window));return
        for b in range(1,3):
            with receiver(f'four-headroom-{b}-{attempt}') as paths:
                d=trial(f'ias4-ref-b{b}-{attempt}',1250,'sync' if b==1 else 'stagger',75900+b,6,paths)
        for b in range(1,6):
            den=f'ias4-ded-b{b}-{attempt}'
            if b%2:guest(den,12)
            with receiver(f'four-held-b{b}-{attempt}') as paths:
                for phase in (['sync','stagger'] if b%2 else ['stagger','sync']):
                    for role in (['co','alone'] if (b+(phase=='sync'))%2 else ['alone','co']):
                        d=trial(f'ias4-{phase}-b{b}-{role}-{attempt}',1000,phase,75800+b,40,paths,role=='co')
                        records.append(dict(name=d.name,phase=phase,block=b,role=role,ded=den))
                        dump(FOUR/('progress-'+attempt+'.json'),records);print(d.name,flush=True)
            if not b%2:guest(den,12)
    dump(FOUR/('manifest-'+attempt+'.json'),records)

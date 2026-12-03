"""Verify a native SCHED_IDLE compressor on the stock Junction control CPU."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import signal
import subprocess
import time
import types

ROOT=Path('/users/jahnke/junction-dec02-stretch-329924/server')
BASE=ROOT/'followup'
BOOT='55c9e9ad-ad82-4822-b0e4-807c6e312591'
ELF='233b81fc07567dc942bbb5e80cc280df4c4be0d79b70db7a73add6e79ca72c8f'
ZLIB='f61677c7bdb7c2aa2a243ea781bfd16afcb361cede7b4ef76127a9d8eb9a5242'
SUPERVISOR='51f74a520b1664d8544dac62d5f36cfcbdcfc47128e1ba509abcfbd362973412'
STOCK='79f43446fe6906a70e5723a68f836ce202760f37627b40ec4673abd2c0f7bb45'
def sha(path):
    with path.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def clock_ok():
    if time.time()>=1796300100 or time.time()+18>=1796301000:raise ValueError('physical cutoff')
def main():
    p=argparse.ArgumentParser();p.add_argument('name');p.add_argument('scheduler',type=int);p.add_argument('ticks',type=int)
    a=p.parse_args();clock_ok()
    if os.geteuid()!=0 or os.sched_getaffinity(0)!={0} or Path('/proc/sys/kernel/random/boot_id').read_text().strip()!=BOOT or not re.fullmatch(r'jf-host2-b[1-5]-(ded|co)',a.name):raise ValueError('stock native control host or trial')
    g=types.ModuleType('guest');script=BASE/'guest_worker.py';source=script.read_bytes()
    if hashlib.sha256(source).hexdigest()!=SUPERVISOR:raise ValueError('parser source')
    exec(compile(source,str(script),'exec'),g.__dict__)
    h=g.load_host(script);primary=json.loads((BASE/'software.json').read_text())
    image=BASE/'verified_compress_stream';user=pwd.getpwnam('jahnke')
    def scheduler():
        sp=Path('/proc')/str(a.scheduler)
        if g.proc_stat(h,sp)['start_ticks']!=a.ticks or os.sched_getaffinity(a.scheduler)!={3}:raise ValueError('poller changed')
        h.check_exe(sp,ROOT/h.IOKERNEL,STOCK,workspace=ROOT)
        rows={t.name:[sorted(os.sched_getaffinity(int(t.name))),os.sched_getscheduler(int(t.name))] for t in (sp/'task').iterdir()}
        if set(tuple(v[0]) for v in rows.values())!={(2,),(3,)} or any(v!=([[3],0] if int(k)==a.scheduler else [[2],0]) for k,v in rows.items()):raise ValueError('stock CPU/state')
        return dict(pid=a.scheduler,ticks=a.ticks,argv=g.proc_argv(h,sp),tasks=rows)
    phase=h.host_phase('junction',primary)
    if phase['iokernel']['pid']!=a.scheduler or sha(image)!=ELF:raise ValueError('stock phase or worker')
    folder=BASE/'native-control'/a.name;folder.mkdir(parents=True,mode=0o755,exist_ok=False)
    rec=dict(boot=BOOT,name=a.name,seconds=8,phase=phase,scheduler=scheduler(),worker_sha256=ELF,zlib_sha256=ZLIB,samples=[])
    stopped=False
    def halted(*ignored):
        nonlocal stopped
        stopped=True
    for sig in (signal.SIGINT,signal.SIGHUP,signal.SIGTERM):signal.signal(sig,halted)
    with (folder/'worker.log').open('xb') as log:
        def pin():
            os.sched_setaffinity(0,{2});os.sched_setscheduler(0,os.SCHED_IDLE,os.sched_param(0))
        try:
            if stopped:raise InterruptedError('stop before launch')
            clock_ok();rec['host_start_ns']=time.monotonic_ns()
            argv=[str(image),'8','-'];rec['argv']=argv
            proc=subprocess.Popen(argv,stdout=log,stderr=subprocess.STDOUT,env={'LANG':'C','PATH':'/usr/bin:/bin'},preexec_fn=pin,user=user.pw_uid,group=user.pw_gid,extra_groups=[],start_new_session=True)
            pp=Path('/proc')/str(proc.pid);deadline=time.monotonic()+13
            try:
                while proc.poll() is None:
                    if stopped:raise InterruptedError('native worker stopped')
                    if time.monotonic()>=deadline:raise TimeoutError('worker deadline')
                    try:
                        stat=g.proc_stat(h,pp);mask=sorted(os.sched_getaffinity(proc.pid));policy=os.sched_getscheduler(proc.pid)
                        if not rec.get('mapped'):
                            ex=h.check_exe(pp,image,ELF,workspace=ROOT)
                            libs=[]
                            for line in (pp/'maps').read_text().splitlines():
                                words=line.split(None,5)
                                if len(words)==6 and 'x' in words[1] and re.fullmatch(r'(?:/usr)?/lib/x86_64-linux-gnu/libz\.so\.1(?:\.[0-9]+)*',words[5]):
                                    dev=tuple(int(part,16) for part in words[3].split(':'))
                                    libs.append(h.mapping_file(pp,words[0],words[5],(dev,int(words[4]))))
                            if not libs:time.sleep(.002);continue
                            if len(libs)!=1 or libs[0]['sha256']!=ZLIB:raise ValueError('native zlib mapping')
                            rec['mapped']={'elf':ex,'zlib':libs[0]};rec['start_ticks']=stat['start_ticks']
                        if mask!=[2] or policy!=os.SCHED_IDLE or stat['start_ticks']!=rec['start_ticks'] or stat['cpu']!=2:raise ValueError('native worker placement')
                        rec['samples'].append(dict(host_ns=time.monotonic_ns(),cpu=2,policy=policy,pid=proc.pid,schedstat=(pp/'schedstat').read_text().strip()))
                    except (ProcessLookupError,FileNotFoundError):
                        if proc.poll() is None:raise
                    time.sleep(.025)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:proc.kill();proc.wait(timeout=3)
                rec['host_end_ns']=time.monotonic_ns();rec['exit']=proc.returncode
            if rec['exit'] or len(rec['samples'])<50:raise ValueError('failed native run or missing samples')
            rec['host_span_ns']=rec['host_end_ns']-rec['host_start_ns']
            rec['first_verified_ns']=rec['samples'][0]['host_ns'];rec['last_verified_ns']=rec['samples'][-1]['host_ns']
            g.collect(folder,(folder/'worker.log').read_bytes(),rec)
            if 'work_error' in rec or rec['work']['zlib_version']!='1.3':raise ValueError(rec.get('work_error','wrong zlib'))
            rec['after_scheduler']=scheduler();rec['ok']=True
        except BaseException as exc:
            rec['error']=repr(exc);raise
        finally:(folder/'receipt.json').write_text(json.dumps(rec,indent=2)+'\n')
if __name__=='__main__':main()

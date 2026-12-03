"""Capture wakeups and dispatches of one verified, private Memcached instance."""
import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

ROOT=Path('/users/jahnke/junction-dec02-stretch-329924/server/followup')
BOOT='55c9e9ad-ad82-4822-b0e4-807c6e312591'
CUT=datetime.datetime.fromisoformat('2026-12-03T07:15:00-05:00').timestamp()
def save(path,data):path.write_text(json.dumps(data,indent=2)+'\n')
def run(epoch,trial,worker,token):
    if (os.getuid()!=0 or Path('/proc/sys/kernel/random/boot_id').read_text().strip()!=BOOT or time.time()>=CUT
        or not all(re.fullmatch(r'[a-z][a-z0-9-]{1,65}',s) for s in [epoch,trial])):raise ValueError('observation identity or deadline')
    os.sched_setaffinity(0,{0})
    service=ROOT/'services'/epoch;proof=json.loads((service/'verified-server.json').read_text())
    if proof['boot']!=BOOT or proof['stack']!='linux' or proof['instance']!=epoch or proof['port']!=43091 or proof['launch_token']!=token:raise ValueError('unexpected service')
    pid=proof['pid'];pc=Path('/proc')/str(pid);tids=sorted(int(t.name) for t in (pc/'task').iterdir())
    if (not tids or len(tids)>32 or not all(os.sched_getaffinity(t)=={4} for t in tids)
        or Path(os.readlink(pc/'exe'))!=ROOT/'service-bin/usr/bin/memcached'):raise ValueError('service identity or migration')
    expected=json.loads((service/'process-maps.json').read_text())
    def birth(text):return text.rsplit(')',1)[1].split()[19]
    start=birth((pc/'stat').read_text())
    def members():
        return [[t,int(birth((pc/'task'/str(t)/'stat').read_text()))] for t in sorted(int(x.name) for x in (pc/'task').iterdir())]
    if members()!=proof['primed_thread_set']:raise ValueError('service membership changed before observing')
    executable=pc/'exe'
    with executable.open('rb') as f:elfdigest=hashlib.file_digest(f,'sha256').hexdigest()
    if (expected['pid']!=pid or start!=birth(expected['stat']) or expected['exe']['sha256']!=elfdigest or
        elfdigest!=proof['server_elf_sha256']):raise ValueError('reused service PID or different executable')
    folder=ROOT/'dispatch'/trial
    if folder.resolve()!=folder:raise ValueError('noncanonical observation folder')
    folder.mkdir(mode=0o755,parents=True,exist_ok=False)
    extra=[pid]
    if worker:
        w=json.loads((ROOT/'background'/trial/'verified.json').read_text());wp=w['pid']
        if w['cpu']!=[4] or w['policy']!=5 or os.sched_getaffinity(wp)!={4} or os.sched_getscheduler(wp)!=5:raise ValueError('worker placement')
        wc=Path('/proc')/str(wp)
        if birth((wc/'stat').read_text())!=w['start_ticks'] or (wc/'exe').resolve()!=ROOT/'verified_compress':
            raise ValueError('worker identity')
        with (wc/'exe').open('rb') as f:
            if hashlib.file_digest(f,'sha256').hexdigest()!=w['elf_sha256']:raise ValueError('worker ELF')
        extra.append(wp)
    stamp="""import json,os,sys,time
from pathlib import Path
p=Path(sys.argv[1]);q=p.with_suffix('.tmp')
q.write_text(json.dumps(dict(monotonic_ns=time.monotonic_ns(),pid=os.getpid())));q.rename(p);time.sleep(44);p.with_name('trace-end.json').write_text(json.dumps(dict(monotonic_ns=time.monotonic_ns())))
"""
    perf=['/usr/bin/perf','record','-q','--no-buildid','--clockid','mono','-m','64','-a','-o',str(folder/'perf.data')]
    filt=' || '.join('pid == '+str(t) for t in tids)
    wake=['-e','sched:sched_wakeup','--filter',filt];sw=' || '.join(f'{which}_pid == {t}' for t in tids for which in ['prev','next'])
    perf+=wake+['-e','sched:sched_switch','--filter',sw,'--','python3','-c',stamp,str(folder/'ready.json')]
    occ=ROOT/'occupancy'/f'{trial}.jsonl'
    oa=['python3',str(ROOT/'occupancy.py'),'sample',str(occ),'44']
    for p in extra:oa+=['--pid',str(p)]
    rec=dict(boot=BOOT,service=epoch,launch_token=token,pid=pid,leader_start=start,tids=tids,worker=extra[1:] or None,perf=perf,occupancy=oa,start=time.monotonic_ns())
    save(folder/'launch.json',rec)
    with (folder/'perf.log').open('x') as pl,(folder/'occupancy.log').open('x') as ol:
        o=subprocess.Popen(['timeout','-k','2s','50s',*oa],stdout=ol,stderr=subprocess.STDOUT)
        try:q=subprocess.run(['timeout','-k','2s','50s',*perf],stdout=pl,stderr=subprocess.STDOUT,timeout=57)
        finally:o.wait(timeout=55)
    rec.update(perf_exit=q.returncode,occupancy_exit=o.returncode,end=time.monotonic_ns())
    if q.returncode==0:
        with (folder/'events.txt').open('x') as f,(folder/'decode.log').open('x') as log:
            d=subprocess.run(['/usr/bin/perf','script','--ns','--show-lost-events','-F','comm,tid,time,event,trace','-i',str(folder/'perf.data')],stdout=f,stderr=log,timeout=40)
        rec['decode_exit']=d.returncode
    if (pc/'stat').exists():
        rec['same_leader']=(pc/'stat').read_text().rsplit(')',1)[1].split()[19]==start
        rec['same_tids']=members()==proof['primed_thread_set']
    save(folder/'receipt.json',rec)
    if q.returncode or o.returncode or rec.get('decode_exit')!=0 or not rec.get('same_leader') or not rec.get('same_tids'):raise ValueError('event capture incompletely qualified')
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('epoch');p.add_argument('trial');p.add_argument('--worker',action='store_true');p.add_argument('--token',required=True)
    a=p.parse_args();run(a.epoch,a.trial,a.worker,a.token)

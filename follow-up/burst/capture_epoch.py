"""Time-bounded capture of synthetic Memcached performance traffic on the data NIC."""
import argparse
import datetime
import hashlib
import json
import os
import re
import select
import subprocess
import sys
import time
from pathlib import Path

BOOT_PATH=Path('/proc/sys/kernel/random/boot_id')
ROOT=Path('/users/jahnke/junction-dec02-stretch-329924')
BOOTS={'server':'55c9e9ad-ad82-4822-b0e4-807c6e312591','client':'02ba7db3-2e78-4005-91de-e9711f73217c'}
IFACE='enp65s0f0np0'
LAUNCH=datetime.datetime.fromisoformat('2026-12-03T07:15:00-05:00').timestamp()
def clocks():
    result=[]
    for _ in range(15):
        m0=time.monotonic_ns();rt=time.time_ns();m1=time.monotonic_ns()
        result.append([m0,rt,m1])
    return result
def save(path,obj):
    tmp=path.with_suffix('.tmp')
    tmp.write_text(json.dumps(obj,indent=2)+'\n')
    tmp.replace(path)
def run(role,ident):
    if BOOT_PATH.read_text().strip()!=BOOTS[role] or not re.fullmatch(r'wire-[a-z0-9-]{1,50}',ident):raise ValueError('capture identity')
    if time.time()>=LAUNCH:raise ValueError('launch window closed')
    nic=Path('/sys/class/net')/IFACE
    if (nic/'device').resolve().name!='0000:41:00.0':raise ValueError('wrong data NIC')
    local='10.10.1.1' if role=='server' else '10.10.1.2'
    network=json.loads(subprocess.check_output(['ip','-j','-4','addr','show',IFACE]))
    if {a['local'] for n in network for a in n['addr_info']}!={local}:raise ValueError('unexpected interface address')
    dest=ROOT/role/'followup'/'captures'/ident;dest.mkdir(mode=0o700,parents=True,exist_ok=False)
    path=dest/'data.pcap'
    cmd=['sudo','-n','taskset','-c','0','timeout','--signal=INT','--kill-after=3s','20s','tcpdump','-nn','-p','-i',IFACE,'-j','host','--time-stamp-precision=nano','-s','65535','-U','-c','120000','-w','-','tcp and host 10.10.1.1 and host 10.10.1.2 and port 43091']
    samples=[]
    record=dict(boot=BOOTS[role],role=role,ident=ident,before=clocks(),argv=cmd,ready=False)
    with path.open('xb') as out,(dest/'tcpdump.log').open('xb') as log:
        p=subprocess.Popen(cmd,stdout=out,stderr=subprocess.PIPE)
        deadline=time.monotonic()+27
        while time.monotonic()<deadline:
            m0=time.monotonic_ns();rt=time.time_ns();m1=time.monotonic_ns();samples.append([m0,rt,m1])
            if select.select([p.stderr],[],[],.005)[0]:
                line=p.stderr.readline()
                if not line:break
                log.write(line);log.flush()
                if b'listening on '+IFACE.encode() in line:
                    record['ready']=True;save(dest/'ready.json',record)
        rc=p.wait(timeout=4)
    record.update(after=clocks(),samples=samples,exit=rc,bytes=path.stat().st_size)
    with path.open('rb') as f:record['sha256']=hashlib.file_digest(f,'sha256').hexdigest()
    save(dest/'receipt.json',record)
    if rc!=124 or not record['ready']:raise RuntimeError(str(record))
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('role',choices=BOOTS);p.add_argument('ident')
    a=p.parse_args();run(a.role,a.ident)

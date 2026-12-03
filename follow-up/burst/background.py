"""Supervise an identified SCHED_IDLE compressor and capture actual pinning and scheduling."""
import argparse,datetime,hashlib,json,os,signal,subprocess,time
from pathlib import Path
def main():
    p=argparse.ArgumentParser();p.add_argument('name');p.add_argument('seconds',type=int);p.add_argument('--cpu',type=int,choices=(3,4),default=4);a=p.parse_args()
    root=Path('/users/jahnke/junction-dec02-stretch-329924/server/followup')
    assert Path('/proc/sys/kernel/random/boot_id').read_text().strip()=='55c9e9ad-ad82-4822-b0e4-807c6e312591'
    assert a.name.isascii() and a.name.replace('-','').isalnum() and 1<=a.seconds<=220
    deadline=datetime.datetime.fromisoformat('2026-12-03T07:30:00-05:00').timestamp()
    assert time.time()<deadline-900 and time.time()+a.seconds+10<deadline and not Path('/sys/module/ksched').exists()
    folder=root/'background'/a.name;folder.mkdir(mode=0o700,parents=True,exist_ok=False)
    elf=root/'verified_compress'
    manifest=json.loads((root/'software.json').read_text())
    with elf.open('rb') as f:digest=hashlib.file_digest(f,'sha256').hexdigest()
    assert digest==manifest[str(elf)]
    args=['timeout','-k','2s',str(a.seconds+7)+'s','taskset','-c',str(a.cpu),'chrt','-i','0',str(elf),str(a.seconds),str(folder/'work.csv')]
    with (folder/'worker.log').open('x') as log:
        child=subprocess.Popen(args,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
        try:
            for _ in range(500):
                if child.poll() is not None:raise RuntimeError('background exited before PID verification')
                ids=Path(f'/proc/{child.pid}/task/{child.pid}/children').read_text().split()
                if len(ids)==1:
                    pid=int(ids[0]);proc=Path('/proc')/str(pid)
                    try:
                        if (proc/'exe').resolve()==elf:break
                    except FileNotFoundError:pass
                time.sleep(.002)
            else:raise RuntimeError('could not identify exclusive worker')
            observed=dict(elf_sha256=digest,pid=pid,policy=os.sched_getscheduler(pid),cpu=sorted(os.sched_getaffinity(pid)),argv=args,proc_sched=(proc/'sched').read_text(),at_ns=time.monotonic_ns())
            assert observed['policy']==os.SCHED_IDLE and observed['cpu']==[a.cpu]
            (folder/'verified.json').write_text(json.dumps(observed,indent=2)+'\n')
            rc=child.wait(timeout=a.seconds+10);assert rc==0,rc
        finally:
            if child.poll() is None:
                os.killpg(child.pid,signal.SIGTERM)
                try:child.wait(timeout=3)
                except subprocess.TimeoutExpired:os.killpg(child.pid,signal.SIGKILL);child.wait()
        (folder/'complete.json').write_text(json.dumps({'exit':child.returncode,'work_bytes':(folder/'work.csv').stat().st_size})+'\n')
if __name__=='__main__':main()

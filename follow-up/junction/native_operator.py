"""Calibrate the no-patch alternative for a native-compatible batch task on CPU2."""
import concurrent.futures
import contextlib
import json
import re
import time
import csv
import os
from pathlib import Path
import subprocess
import tarfile
import threading
from configs import HERE,OUT,expected,ops,phase,raw,server,svcroot
from study import PORT,SECS,audit,check_live,detail,dump,get,service,sha,stats,summarize,witness
from capacity_trial import case
from remote_trial import capture_role,put,ssh
from share_stage import select
from pacing import first_writes
from summary_tables import table
from guest_worker import parse_work, SUMMARY
from native_control import ELF, STOCK, ZLIB

def work(name, script='native_control.py'):
    directory=OUT/'native-control'/name;directory.mkdir(parents=True,exist_ok=False)
    state=json.loads((ops/'current-scheduler.json').read_text())
    args=['sudo','-n','taskset','-c','0','python3',svcroot+'/'+script,name,str(state['pid']),str(state['start_ticks'])]
    dump(directory/'argv.json',args)
    with (directory/'supervisor.log').open('xb') as log:
        rc=None
        try:
            rc=subprocess.run(ssh(server,args),stdout=log,stderr=subprocess.STDOUT,timeout=30).returncode
        finally:
            remote=svcroot+'/native-control/'+name
            # The remote 13-second watchdog and the host cutoff bound actual work.
            # Inspect after a lost SSH result and retain the supervisor evidence.
            state_remote=subprocess.run(ssh(server,['sudo','-n','test','-d',remote]),timeout=10).returncode
            dump(directory/'transport.json',dict(exit=rc,remote_directory=state_remote==0))
            if not state_remote:
                for _ in range(15):
                    if not subprocess.run(ssh(server,['sudo','-n','test','-f',remote+'/receipt.json']),timeout=6).returncode:break
                    time.sleep(1)
                capture_role(server,remote,directory/'host.tar.gz')
    if rc!=0:raise ValueError('native worker '+name)
    return parse(name)
def parse(name):
    with tarfile.open(OUT/'native-control'/name/'host.tar.gz') as t:
        r=json.load(t.extractfile('./receipt.json'));data=t.extractfile('./work.csv').read();log=t.extractfile('./worker.log').read()
    from hashlib import sha256
    folder=OUT/'native-control'/name
    argv=json.loads((folder/'argv.json').read_text())
    status=json.loads((folder/'transport.json').read_text())
    if status!={'exit':0,'remote_directory':True} or argv[-3:]!=[name,str(r['scheduler']['pid']),str(r['scheduler']['ticks'])]:
        raise ValueError('worker transport or launch identity')
    sample=r['samples'];span=r['host_end_ns']-r['host_start_ns']
    recalculated=parse_work(data,8,span)
    summaries=[SUMMARY.fullmatch(line) for line in log.splitlines() if b'verified_compress version' in line]
    if (len(summaries)!=1 or summaries[0] is None or (summaries[0][1],int(summaries[0][2]))!=(b'1.3',recalculated['units']) or
            recalculated!={k:v for k,v in r['work'].items() if k!='zlib_version'} or r['work']['zlib_version']!='1.3'
            or span!=r['host_span_ns'] or len(sample)<50 or len({s['pid'] for s in sample})!=1
            or [s['host_ns'] for s in sample]!=sorted(set(s['host_ns'] for s in sample))
            or not r['host_start_ns']<=r['first_verified_ns']==sample[0]['host_ns']<sample[-1]['host_ns']==r['last_verified_ns']<=r['host_end_ns']
            or r['worker_sha256']!=ELF or r['zlib_sha256']!=ZLIB or r['phase']['iokernel']['sha256']!=STOCK
            or sha256(log).hexdigest()!=r['guest_log']['sha256']):
        raise ValueError('compression proof, clock or samples')
    if (not r['ok'] or r['name']!=name or r['boot']!=server['boot'] or r['exit']!=0 or r['scheduler']!=r['after_scheduler']
            or sha256(data).hexdigest()!=r['work']['sha256'] or data not in log or r['mapped']['elf']['sha256']!=r['worker_sha256']
            or r['mapped']['zlib']['sha256']!=r['zlib_sha256'] or any(s['cpu']!=2 or s['policy']!=5 for s in r['samples'])):
        raise ValueError('native control custody')
    return dict(**{k:r[k] for k in ('host_start_ns','host_end_ns','first_verified_ns','last_verified_ns')},
                units=r['work']['units'],mib_s=r['work']['verified_bytes']*1e9/2**20/r['host_span_ns'],argv=r['scheduler']['argv'],scheduler_pid=r['scheduler']['pid'],scheduler_ticks=r['scheduler']['ticks'])
@contextlib.contextmanager
def observe(folder,ids,bg,script='native_control.py'):
    if bg or len(ids)!=1:raise ValueError('expected one foreground')
    stop=threading.Event()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        def run():
            if not stop.wait(7):return work(folder.name,script)
        f=pool.submit(run)
        try:yield
        finally:
            stop.set()
            if f.result(timeout=175) is None:raise ValueError('no worker overlap')
def one(v):
        rows=[]
        c,a=(raw/'capacity'/v[k] for k in ('co','alone'))
        g=parse(v['co']);den=parse(v['ded']);w=json.loads((c/'analysis.json').read_text())['common_server_window_ns']
        ready=json.loads((raw/'services'/v['epoch']/'verified-server.json').read_text())
        phase=ready['phase']['iokernel']
        proof=json.loads((raw/'services'/v['epoch']/'scheduler-start.json').read_text())
        if (phase['pid']!=g['scheduler_pid'] or phase['sha256']!=STOCK
                or proof['pid']!=g['scheduler_pid'] or proof['ticks']!=g['scheduler_ticks'] or proof['boot']!=server['boot']):raise ValueError('worker and foreground scheduler differ')
        native=json.loads((c/'native-worker.json').read_text())
        if native!={'cpu':2,'scheduler_pid':g['scheduler_pid'],'scheduler_ticks':g['scheduler_ticks'],'archive_sha256':sha(OUT/'native-control'/v['co']/'host.tar.gz')}:
            raise ValueError('native co-tenant provenance differs')
        if (not w or not w[0]<g['host_start_ns']<g['host_end_ns']<w[1] or g['argv']!=expected(v['wake'])
                or g['argv']!=den['argv']):raise ValueError('incorrect native stock reference')
        for d,over,pacing in zip([c,a],detail(c,a,g),first_writes(c,a,g),strict=True):
            r=audit(dict(case=d.name,epoch=v['epoch'],mode=v['mode']))
            co=d==c
            rows.append(dict(case=d.name,mode=v['mode'],block=v['block'],co=co,
                        native_core_equivalents=g['mib_s']/den['mib_s'] if co else 0,worker_mib_s=g['mib_s'] if co else 0,
                        dedicated_mib_s=den['mib_s'],units=g['units'] if co else 0,achieved=r['min_achieved_pct']*40,
                        whole_us=r['all_p99_us'],first_us=r['first_p99_us'],failed=r['failed'],**over,**pacing,
                        qualifies=r['gate'] and over['subset_gate'] and min(pacing['full_write'],pacing['overlap_write'])>=.99))
        return rows
def analyze(records):
    rows=[]
    for v in records:
        try:
            rows.extend(dict(**row,reason='') for row in one(v))
        except (ValueError,FileNotFoundError,KeyError,tarfile.TarError) as exc:
            for role in ('co','alone'):
                case=v[role];result=dict(case=case,mode=v['mode'],block=v['block'],co=role=='co',qualifies=False,reason=str(exc))
                path=raw/'capacity'/case/'screen.json'
                if path.exists():
                    endpoint=json.loads(path.read_text())['per_service'][0]
                    result.update(whole_us=endpoint['all_p99_us'],first_us=endpoint['first_p99_us'],failed=endpoint['errors'],achieved=endpoint['achieved'])
                rows.append(result)
    fields=list(dict.fromkeys(k for row in rows for k in row))
    with (OUT/'native-control.csv').open('w',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=fields);writer.writeheader();writer.writerows(rows)
def acquire(name,b,seed,mode,script='native_control.py'):
    ded = name+'-ded'
    def observer(folder,ids,bg):
        return observe(folder,ids,bg,script)
    with phase(mode):
        if b%2:work(ded,script)
        with service('junction',name,PORT,seconds=250,junction_profile=mode) as ep:
            observed=json.loads((ep/'verified-server.json').read_text())['phase']['iokernel']['pid']
            snap=json.loads(get(server,['python3','-c',"import json,sys;from pathlib import Path;p=Path('/proc')/sys.argv[1];print(json.dumps(dict(pid=int(sys.argv[1]),ticks=int((p/'stat').read_text().rsplit(')',1)[1].split()[19]),boot=Path('/proc/sys/kernel/random/boot_id').read_text().strip())))",str(observed)]))
            dump(ep/'scheduler-start.json',snap)
            for co in ((False,True) if b%2 else (True,False)):
                tag=name+('-co' if co else '-alone');before=stats(PORT)
                d=case(tag,'isolated',[PORT],4000,'sync',seed,SECS,epochs=[ep],observer=observer if co else None)
                after=stats(PORT);q=summarize(d);n=q['per_service'][0]['n']
                dump(d/'counts.json',dict(before=before,after=after,n=n))
                if co:
                    g=parse(tag)
                    dump(d/'native-worker.json',dict(cpu=2,scheduler_pid=g['scheduler_pid'],scheduler_ticks=g['scheduler_ticks'],
                                                    archive_sha256=sha(OUT/'native-control'/tag/'host.tar.gz')))
                if not witness(before,after,n):dump(d/'count-discrepancy.json',dict(scheduled=n))
        if not b%2:work(ded,script)

def main():
    from configs import MODES
    import argparse
    p=argparse.ArgumentParser();p.add_argument('action',choices=('run','analyze'));a=p.parse_args()
    path=OUT/'native-control-cells.json'
    if a.action=='analyze':
        source=path if path.exists() else OUT/'native-control-plan.json'
        analyze(json.loads(source.read_text()));return
    check_live();best=select(OUT/'hwf1-cells.csv');mode=best.removesuffix('be1');wake=MODES[mode][0]
    script=HERE/'native_control.py';put(server,script,svcroot+'/native_control.py')
    records=[dict(block=b,co=f'jf-host2-b{b}-co',alone=f'jf-host2-b{b}-alone',ded=f'jf-host2-b{b}-ded',
                  epoch=f'jf-host2-b{b}',mode=mode,wake=wake) for b in range(1,6)]
    dump(OUT/'native-control-plan.json',records)
    for b in range(1,6):
        name=f'jf-host2-b{b}';ded=name+'-ded'
        try:
            acquire(name,b,79300+b,mode)
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError, tarfile.TarError) as exc:
            dump(OUT/(name+'-failure.json'),dict(block=b,error=repr(exc)))
            print(name,'failed',repr(exc),flush=True)
            if b==1 and not (OUT/'native-control'/ded/'host.tar.gz').is_file():raise
        dump(OUT/'native-control-progress.json',records[:b]);print(name,flush=True)
    dump(path,records);analyze(records)
if __name__=='__main__':main()

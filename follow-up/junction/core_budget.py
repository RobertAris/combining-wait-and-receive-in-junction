"""Host-time accounting in the strict interior of a verified study worker epoch."""
import argparse
import csv
import json
import tarfile
from pathlib import Path
from configs import OUT,raw
from summary_tables import table


def member(tar,name):
    return tar.extractfile('./'+name)


def ticks(sample):
    return sample['worker']['user_ticks']+sample['worker']['system_ticks']


def analyze_row(row,hz):
    ep=raw/'services'/row['epoch']
    g=raw/'ias/guests'/row['case']
    with tarfile.open(g/'evidence.tar.gz') as t:
        receipt=json.load(member(t,'receipt.json'))
        worker=[json.loads(l) for l in member(t,'samples.jsonl')]
    if not receipt['ok'] or any(r['cpus']!=[4] or r['worker']['start_ticks']!=receipt['child']['start_ticks'] for r in worker):
        raise ValueError('worker identity/CPU')
    with tarfile.open(ep/'host.tar.gz') as t:
        ready=json.load(member(t,'verified-server.json'))
        rows=[json.loads(l) for l in member(t,'task-samples.jsonl')]
    rows=[r for r in rows if worker[0]['host_ns']<r['monotonic_ns']<worker[-1]['host_ns']]
    if len(rows)<3:raise ValueError('insufficient simultaneous custody')
    fg=[]
    for r in rows:
        tasks=[v for v in r['threads'].values() if v['cpus']==[4]]
        if len(tasks)!=1 or r['pid']!=ready['pid']:raise ValueError('unexpected foreground placement')
        fg.append(list(map(int,tasks[0]['schedstat'].split())))
    t0,t1=(rows[i]['monotonic_ns'] for i in (0,-1))
    span=(t1-t0)/1e9
    first_lo=next(s for s in reversed(worker) if s['host_ns']<=t0)
    first_hi=next(s for s in worker if s['host_ns']>=t0)
    end_lo=next(s for s in reversed(worker) if s['host_ns']<=t1)
    end_hi=next(s for s in worker if s['host_ns']>=t1)
    # Each reported user/system counter is in whole jiffies. Allow two ticks
    # of difference uncertainty. Endpoint sampling is not simultaneous.
    be_lo=max(0.,(ticks(end_lo)-ticks(first_hi)-2)/hz/span)
    be_hi=min(1.,(ticks(end_hi)-ticks(first_lo)+2)/hz/span)
    scheduled=(fg[-1][0]-fg[0][0])/1e9/span
    visits=(fg[-1][2]-fg[0][2])/span
    return dict(case=row['case'],mode=row['mode'],block=row['block'],span_s=span,
                fg_residency=scheduled,fg_dispatches_s=visits,worker_residency_lo=be_lo,
                worker_residency_hi=be_hi,remainder_hi=max(0.,1-scheduled-be_lo),
                remainder_lo=max(0.,1-scheduled-be_hi),work_fraction=row['common_work_fraction'],
                guest_work_per_cpu_mib_s=int(receipt['work']['verified_bytes'])/(2**20)/(receipt['work']['guest_thread_cpu_span_ns']/1e9))


def run(inputs,path,clock):
    hz=json.loads(clock.read_text())['hz']
    if isinstance(hz,bool) or not isinstance(hz,int) or hz<=0:raise ValueError('missing host CLK_TCK')
    rows=[]
    for file in inputs:
        with file.open() as stream:
            rows.extend(analyze_row(r,hz) for r in csv.DictReader(stream) if r['co']=='True')
    table(path,rows)


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('output',type=Path)
    p.add_argument('clock',type=Path)
    p.add_argument('inputs',nargs='+',type=Path)
    args=p.parse_args();run(args.inputs,args.output,args.clock)

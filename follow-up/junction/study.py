"""Calibrate a stock IAS baseline and measure cache SLOs jointly with verified work."""
import argparse
import concurrent.futures
import contextlib
import csv
import json
import math
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path
from configs import HERE,MODES,OUT,phase,stage,expected
from worker_profiles import profile,settings,verify_config
from ias_cpu_snapshot import snapshot
sys.path.insert(0,str(HERE.parent/'ias'))
from campaign import guest,verified_guest,thresholds
from capacity_trial import case
from capacity_campaign import summarize
from compare_capacity import reduce_trial,read
from remote_trial import capture_role,check_live,client,dump,get,raw,server,service,sha,ssh,stats,svcroot
from summary_tables import table

PORT=44141
SECS=24
BG_SECS=8

def witness(before,after,n):
    return (before['pid']==after['pid'] and before['version']==after['version']=='1.6.24'
            and all(int(after[k])-int(before[k])==n for k in ('cmd_get','get_hits'))
            and all(int(after[k])==int(before[k]) for k in ('get_misses','evictions')))

def runtime_counters():
    code="""import json,socket,struct,time
a=time.monotonic_ns()
with socket.create_connection(('10.10.1.1',40),2) as s:
 s.settimeout(2);s.sendall(b's');f=s.makefile('rb')
 n=struct.unpack('<Q',f.read(8))[0];assert 0<n<=65535
 body=f.read(n);assert len(body)==n and body.endswith(bytes(1));body=body[:-1]
 r=dict((k,int(v)) for k,v in (x.split(':') for x in body.decode('ascii').split(',')))
print(json.dumps(dict(client_before=a,client_after=time.monotonic_ns(),stats=r)))
"""
    return json.loads(get(client,['python3','-c',code],timeout=7))

@contextlib.contextmanager
def observer(folder,ids,bg,mode,co,diag):
    if bg or len(ids)!=1:raise ValueError('incorrect collector or Linux compressor')
    helper=profile(MODES[mode][0],*settings())
    stop=threading.Event()
    def measured_worker():
        if not stop.wait(7):return guest(folder.name,BG_SECS,helper)
    with contextlib.ExitStack() as scope:
        if diag:
            if diag=='tcp':
                from rx_client import observing
                scope.enter_context(observing(folder))
            if diag != 'counters':
                from trace_window import observation
                scope.enter_context(observation(folder,ids[0],diag))
            snapshot(folder/'ias-before.json',expected(MODES[mode][0]))
            dump(folder/'runtime-before.json',runtime_counters())
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(measured_worker) if co else None
            try:yield
            finally:
                stop.set()
                if future and future.result(timeout=60) is None:raise ValueError('cache load ended before co-tenant')
                if diag:
                    dump(folder/'runtime-after.json',runtime_counters())
                    snapshot(folder/'ias-after.json',expected(MODES[mode][0]))

def verified_den(name,mode):
    helper=profile(MODES[mode][0],*settings())
    return guest(name,BG_SECS,helper)
def measure(name,mode,epoch,rate,seed,co,seconds=SECS,diag=None,retain_failed=False):
    folder=raw/'capacity'/name
    if folder.exists():raise ValueError('retain prior trial; use fresh attempt')
    before=stats(PORT)
    obs=lambda path,ids,bg:observer(path,ids,bg,mode,co,diag)
    d=case(name,'isolated',[PORT],rate,'sync',seed,seconds,epochs=[epoch],observer=obs if co or diag else None)
    after=stats(PORT);q=summarize(d);n=q['per_service'][0]['n']
    dump(d/'counts.json',dict(before=before,after=after,n=n))
    if not witness(before,after,n):
        dump(d/'count-discrepancy.json',dict(scheduled=n,reason='external counters differ'))
        if not retain_failed:raise ValueError('external count discrepancy '+name)
    return name

def run_cal(attempt,blocks,modes,rates):
    check_live();records=[]
    for b in blocks:
        rotated=modes[(b-1)%len(modes):]+modes[:(b-1)%len(modes)]
        for m in rotated:
            prefix=f'jf-cal-{attempt}-b{b}-{m}';den=prefix+'-ded'
            with phase(m):
                if b%2:verified_den(den,m)
                with service('junction',prefix,PORT,seconds=600,junction_profile=m) as epoch:
                    for rate in rates:
                        for co in ([False,True] if b%2 else [True,False]):
                            name=measure(prefix+f'-{rate}-'+('co' if co else 'alone'),m,epoch,rate,77700+b,co)
                            records.append(dict(case=name,epoch=epoch.name,mode=m,rate=rate,co=co,block=b,ded=den,stage='calibration'))
                            dump(OUT/('cal-progress-'+attempt+'.json'),records);print(name,flush=True)
                if not b%2:verified_den(den,m)
    dump(OUT/('cal-'+attempt+'.json'),records)

def percentile(seq):
    return sorted(seq)[math.ceil(.99*len(seq))-1] if seq else math.inf
def detail(d,baseline,g):
    if sha(d/'0.tsv')!=sha(baseline/'0.tsv'):raise ValueError('unmatched calibration schedule')
    start,stop,end=thresholds(d,g)
    samples=[[],[]]
    with (d/'0.csv').open() as a,(baseline/'0.csv').open() as c:
        for x,y in zip(csv.DictReader(a),csv.DictReader(c),strict=True):
            if x['ordinal']!=y['ordinal'] or x['position']!=y['position']:raise ValueError('ordinal mismatch')
            if start<=int(x['intended_ns'])<stop:
                for idx,v in enumerate((x,y)):
                    intended=int(v['intended_ns']);completion=int(v['completion_ns'])
                    ok=v['status']=='ok' and (idx!=0 or completion<end)
                    samples[idx].append((int(v['position']),int(v['release_ns'])-intended,completion-intended if ok else math.inf,intended,completion))
    metrics=[]
    for seq in samples:
        first=[item for item in seq if item[0]==1];n=len(seq)
        if not first or n<1000:raise ValueError('insufficient overlap')
        first_us=percentile([x[2] for x in first])/1000;all_us=percentile([x[2] for x in seq])/1000
        pacing=sum(0<=x[1]<=10000 for x in first)/len(first);failed=sum(not math.isfinite(x[2]) for x in seq)
        rate=read(d/'trial.json')['rate'];span=max(n/rate,(max(x[4] for x in seq)-seq[0][3])/1e9)
        achieved=(n-failed)/span
        metrics.append(dict(subset_n=n,subset_first_p99_us=first_us,subset_all_p99_us=all_us,subset_failed=failed,
                            subset_pacing=pacing,subset_rps=achieved,subset_gate=not failed and max(first_us,all_us)<=200 and pacing>=.99 and achieved>=.98*rate))
    return metrics

def audit(record):
    d=raw/'capacity'/record['case'];r=reduce_trial(raw,d);counts=read(d/'counts.json')
    ep=raw/'services'/record['epoch'];ready=read(ep/'verified-server.json')
    end=read(ep/'controller-end.json')
    if (not end['ready'] or end['issues'] or end['exit']!=0 or not witness(counts['before'],counts['after'],r['scheduled'])
        or counts['n']!=r['scheduled'] or read(d/'provenance.json')['services'][0]['epoch']!=str(ep.relative_to(raw))):
        raise ValueError('service custody or external counters')
    cfg=record['mode'];base=read(raw/'server-software.json')
    from configs import expected
    # The live service receipt is supplemented by the supervisor's checksum-bound launch record.
    import tarfile
    with tarfile.open(ep/'host.tar.gz') as t:launch=json.load(t.extractfile('./launch.json'))
    if (ready['runtime_sha256']!=base[server['root']+'/baseline/build/junction/junction_run'] or
        ready['server_elf_sha256']!=base[svcroot+'/service-bin/usr/bin/memcached'] or launch['scheduler_argv']!=expected(MODES[cfg][0]) or
        f"runtime_qdelay_us {MODES[cfg][1]}\n" not in launch['config_text'] or not launch['argv'][1].endswith('/foreground-'+cfg+'.config')):
        raise ValueError('configuration or runtime identity')
    return r
def label(row):
    return row.get('treatment',row['mode'])

def analyze(manifest,output,reference_label='fast10'):
    records=read(manifest);rows=[]
    reference={v['block']:v for v in records if label(v)==reference_label and v['co']}
    if set(reference)!={v['block'] for v in records}:raise ValueError('missing dedicated reference for block')
    for co in [x for x in records if x['co']]:
        matches=[x for x in records if not x['co'] and (label(x),x['rate'],x['block'])==(label(co),co['rate'],co['block'])]
        if len(matches)!=1:raise ValueError('missing or ambiguous service-only pair')
        alone,=matches
        d=raw/'capacity'/co['case'];ctrl=raw/'capacity'/alone['case']
        g=verified_guest(d.name,expected(MODES[co['mode']][0]));den=verified_guest(co['ded'],expected(MODES[co['mode']][0]))
        for name in (d.name,co['ded']):
            verify_config(name,co['mode'],co.get('output','pipe'),co.get('be_delay',10))
        win=read(d/'analysis.json')['common_server_window_ns']
        if not win or not win[0]<g['host_start_ns']<g['host_end_ns']<win[1]:raise ValueError('worker fell outside common service window')
        met=detail(d,ctrl,g)
        for i,rec in enumerate([co,alone]):
            r=audit(rec);ratio=g['host_mib_s']/den['host_mib_s'] if rec['co'] else 0.
            ref=reference[rec['block']]
            common_den=verified_guest(ref['ded'],expected(MODES[ref['mode']][0]))['host_mib_s']
            rows.append(dict(**rec,whole_gate=r['gate'],fixed_gate=bool(r['gate'] and met[i]['subset_gate']),
                             scheduled=r['scheduled'],failed=r['failed'],first_p99_us=r['first_p99_us'],all_p99_us=r['all_p99_us'],
                             pacing=r['min_first_pacing'],achieved_rps=rec['rate']*r['min_achieved_pct']/100,common_seconds=r['common_seconds'],
                             worker_mib_s=g['host_mib_s'] if rec['co'] else 0.,guest_mib_s=g['guest_mib_s'] if rec['co'] else 0.,
                             dedicated_mib_s=den['host_mib_s'],common_dedicated_mib_s=common_den,work_fraction=ratio,common_work_fraction=g['host_mib_s']/common_den if rec['co'] else 0.,units=g['units'] if rec['co'] else 0,**met[i]))
    table(output,rows);return rows
if __name__=='__main__':
    p=argparse.ArgumentParser();subs=p.add_subparsers(dest='action',required=True)
    q=subs.add_parser('stage');q=subs.add_parser('cal');q.add_argument('attempt');q.add_argument('--blocks',default='1,2,3');q.add_argument('--modes',default='fast10,slow10,slow20');q.add_argument('--rates',default='4000')
    q=subs.add_parser('analyze');q.add_argument('manifest',type=Path);q.add_argument('output',type=Path);q.add_argument('--reference',default='fast10')
    a=p.parse_args()
    if a.action=='stage':stage()
    elif a.action=='cal':
        if not a.attempt.isalnum() or len(a.attempt)>8:raise ValueError('attempt ID')
        run_cal(a.attempt,list(map(int,a.blocks.split(','))),a.modes.split(','),list(map(int,a.rates.split(','))))
    else:analyze(a.manifest,a.output,a.reference)

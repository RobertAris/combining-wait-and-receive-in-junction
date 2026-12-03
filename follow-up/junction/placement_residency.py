"""Compare simultaneous application execution and remaining poll/control time from raw witnesses."""
import csv
import json
import tarfile
from collections import Counter
from pathlib import Path
from configs import OUT,MODES,expected,raw,share_spec
from study import verified_guest
from core_budget import ticks

def read_archive(path,filenames):
    with tarfile.open(path) as t:
        return {n:([json.loads(l) for l in t.extractfile('./'+n)] if n.endswith('.jsonl') else json.load(t.extractfile('./'+n))) for n in filenames}

def row(name,mode):
    role='candidate' if mode=='shared' else 'stock';tag=name+'-co';folder=raw/'capacity'/tag;w=verified_guest(tag,expected(MODES[mode][0]))
    v=read_archive(raw/'ias/guests'/tag/'evidence.tar.gz',['receipt.json','samples.jsonl'])
    r=v['receipt.json'];samples=v['samples.jsonl'];fg=read_archive(raw/'services'/name/'host.tar.gz',['verified-server.json','task-samples.jsonl'])
    sid=fg['verified-server.json']['pid']
    s0,s1=[json.loads((folder/('ias-'+k+'.json')).read_text()) for k in ('before','after')]
    if s0['hz']!=s1['hz'] or s0['pid']!=s1['pid'] or r['scheduler']['pid']!=s0['pid'] or s0['start_ticks']!=s1['start_ticks']:
        raise ValueError('scheduler identity changed')
    allowed=[2,4] if mode=='shared' else [4]
    frows=[p for p in fg['task-samples.jsonl'] if samples[0]['host_ns']<p['monotonic_ns']<samples[-1]['host_ns']]
    if len(frows)<3:raise ValueError('insufficient simultaneous observations')
    cpu=Counter();parallel=0;stat=[]
    for p in frows:
        if p['pid']!=sid or list(p['threads'])!=[str(sid)]:raise ValueError('other foreground TIDs during stable epoch')
        t=p['threads'][str(sid)];fcpu=int(t['stat'].rsplit(')',1)[1].split()[36])
        if t['cpus']!=[fcpu] or fcpu not in allowed:raise ValueError('unexpected foreground CPU')
        st=list(map(int,t['schedstat'].split()));stat.append(st);cpu[str(fcpu)]+=1
        near=min(samples,key=lambda x:abs(x['host_ns']-p['monotonic_ns']))
        if abs(near['host_ns']-p['monotonic_ns'])>120_000_000:raise ValueError('foreground and worker observations too far apart')
        parallel+=near['worker']['cpu']!=fcpu
    t0,t1=(p['monotonic_ns'] for p in (frows[0],frows[-1]));span=(t1-t0)/1e9
    lo0=max((s for s in samples if s['host_ns']<=t0),key=lambda x:x['host_ns'])
    hi0=min((s for s in samples if s['host_ns']>=t0),key=lambda x:x['host_ns'])
    lo1=max((s for s in samples if s['host_ns']<=t1),key=lambda x:x['host_ns'])
    hi1=min((s for s in samples if s['host_ns']>=t1),key=lambda x:x['host_ns'])
    sec=(s1['before_ns']-s0['before_ns'])/1e9
    by_tid={v['tid']:v for v in s0['threads']};ctrl=dp=0
    if set(by_tid)!={v['tid'] for v in s1['threads']}:raise ValueError('scheduler thread set changed')
    for b in s1['threads']:
        a=by_tid[b['tid']]
        if a['start_ticks']!=b['start_ticks'] or a['affinity']!=b['affinity'] or b['affinity']!=([3] if mode=='shared' or b['tid']==s0['pid'] else [2]):raise ValueError('poll/control CPU changed')
        runtime=(b['schedstat'][0]-a['schedstat'][0])/1e9
        if b['tid']==s0['pid']:dp=runtime
        else:ctrl+=runtime
    return dict(case=tag,mode=mode,role=role,overlap_s=span,worker_residency_low=max(0,(ticks(lo1)-ticks(hi0)-2)/s0['hz']/span),
                worker_residency_high=min(1,(ticks(hi1)-ticks(lo0)+2)/s0['hz']/span),worker_host_mib_s=w['host_mib_s'],
                worker_samples=len(samples),worker_cpus=dict(Counter(str(s['worker']['cpu']) for s in samples)),foreground_cpus=dict(cpu),
                separate_cpu_snapshots=parallel,paired_snapshots=len(frows),foreground_residency=(stat[-1][0]-stat[0][0])/1e9/span,
                foreground_dispatches_s=(stat[-1][2]-stat[0][2])/span,poller_core=dp/sec,control_ms=ctrl*1000,control_interval_s=sec)
if __name__=='__main__':
    rows=[row('jf-shdiag1-stock',share_spec()['base_mode']),row('jf-shdiag1-candidate','shared')]
    (OUT/'share-diagnostic.json').write_text(json.dumps(rows,indent=2)+'\n')

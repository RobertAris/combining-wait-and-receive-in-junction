"""Validate both TCP streams, then describe intervals on clocks local to each endpoint."""
import argparse
import bisect
import csv
import json
import math
import re
import statistics
import tempfile
from collections import defaultdict
from pathlib import Path
from packet_timing import analyze as packets
from quick import pct
from remote_trial import dump,raw,sha

class Clock:
    """Use adjacent brackets; allow 500 ppm drift and retain intersection or reject clock steps."""
    def __init__(self,receipt):
        rows=sorted(receipt['before']+receipt['samples']+receipt['after'],key=lambda r:r[0])
        self.times=[r[1] for r in rows];self.rows=rows
        if self.times!=sorted(self.times):raise ValueError('realtime moved backwards')
        for a,b in zip(rows,rows[1:]):
            diff=abs((b[1]-a[1])-((b[2]+b[0]-a[2]-a[0])/2))
            if diff>(a[2]-a[0]+b[2]-b[0])/2+(b[2]-a[0])*0.00051+1000:raise ValueError('clock step or rate outside bound')
    def bounds(self,ts):
        i=bisect.bisect_right(self.times,ts)
        if not 0<i<len(self.times):raise ValueError('capture timestamp outside sampled clocks')
        bounds=[]
        for lo,rt,hi in self.rows[i-1:i+1]:
            delta=ts-rt;slack=math.ceil(abs(delta)*.000501)+1000
            bounds.append((lo+delta-slack,hi+delta+slack))
        low=max(x[0] for x in bounds);high=min(x[1] for x in bounds)
        if low>high:raise ValueError('same-host clock bounds do not intersect')
        return low,high

def audit(d,root):
    trial=json.loads((d/'trial.json').read_text());a=root/trial['raw']
    if not trial['raw_complete'] or trial['exit'] or sha(a)!=trial['raw_sha256']:raise ValueError('trial proof')
    local={};drop={};clocks={};timestamps={}
    for role in (['client','server'] if trial['stack']=='linux' else ['client']):
        if trial['block']==4:break
        receipt=json.loads((d/(role+'-receipt.json')).read_text());cap=d/(role+'.pcap')
        if sha(cap)!=receipt['sha256'] or cap.stat().st_size!=receipt['bytes']:raise ValueError('capture file mismatch')
        log=(d/(role+'-tcpdump.log')).read_text()
        timestamps[role]=dict(requested='host',
                              requested_unsupported="timestamp type 'host'" in log and 'not supported' in log,
                              selected_type=None,
                              cross_domain_verified=False)
        m=re.search(r'(\d+) packets? dropped by kernel',log)
        if not m:raise ValueError('missing capture drop count')
        drop[role]=int(m[1]);dest=d/(role+'-packets.csv')
        if dest.exists():
            with tempfile.TemporaryDirectory() as tmp:
                repeated=Path(tmp)/'rows.csv';packets(str(cap),str(a),str(repeated))
                if sha(repeated)!=sha(dest):raise ValueError('reconstructed packet CSV differs '+str(dest))
        else:packets(str(cap),str(a),str(dest))
        local[role]=list(csv.DictReader(dest.open()))
        clocks[role]=Clock(receipt)
    rows=list(csv.DictReader(a.open()))
    if any(len(v)!=len(rows) for v in local.values()):raise ValueError('capture coverage differs from raw')
    out=[];lastconn={}
    for i,row in enumerate(rows):
        pos=int(row['position']);conn=int(row['conn']);c=int(row['completion_ns']);inten=int(row['intended_ns'])
        prev=lastconn.get(conn,0);lastconn[conn]=c
        if pos<=0:continue
        rt=(c-inten)/1000 if row['status']=='ok' else math.inf
        x=dict(stack=trial['stack'],block=trial['block'],gap=trial['gap_us'],pos=pos,arm=row['arm'],app_us=rt,overlap=prev>inten,miss=rt>200)
        for role,v in local.items():
            wire=v[i]
            if any(wire[k]!=val for k,val in row.items()):raise ValueError('application and packet IDs differ')
            wire_us=int(wire['duration_ns'])/1000
            x.update({role+'_us':wire_us,role+'_observed_late':wire_us>200,role+'_ambiguous':wire['timing_status']!='positive',
                      role+'_coalesced':int(wire['reply_same_packet']),role+'_duplicates':int(wire['request_retransmissions'])+int(wire['reply_retransmissions'])})
            if role=='client':
                low,hi=clocks[role].bounds(int(wire['request_pcap_ns']))
                rep_lo,rep_hi=clocks[role].bounds(int(wire['reply_pcap_ns']))
                x.update(pre_lower_us=(low-inten)/1000,pre_upper_us=(hi-inten)/1000,
                         post_lower_us=(c-rep_hi)/1000,post_upper_us=(c-rep_lo)/1000,
                         conversion_width_us=max(hi-low,rep_hi-rep_lo)/1000)
        out.append(x)
    dump(d/'coverage.json',dict(drop_counts=drop,matched_requests=len(rows),captured_roles=list(local),
                               capture_timestamps=timestamps,
                               residuals_require_capture_clock_to_be_host_realtime=True,
                               endpoint_span_comparison_valid=bool(local) and all(n==0 for n in drop.values())))
    return out
def summarize():
    allrows=[];result=[]
    for d in sorted((raw/'wire').glob('wire-*/trial.json')):
        allrows+=audit(d.parent,raw)
    for level in ['block','pooled']:
        groups=defaultdict(list)
        for r in allrows:
            b=r['block'] if level=='block' else 'control' if r['block']==4 else 'captured'
            groups[r['stack'],r['gap'],b,r['pos']].append(r)
        for (stack,gap,b,pos),rows in groups.items():
            missed=[r for r in rows if r['miss']]
            x=dict(level=level,stack=stack,gap=gap,block=b,pos=pos,n=len(rows),app_misses=len(missed),overlap=sum(r['overlap'] for r in rows)/len(rows),app_p99_us=pct([v['app_us'] for v in rows]))
            for role in ['client','server']:
                has=role+'_us' in rows[0]
                x[role+'_p99_us']=pct([r[role+'_us'] for r in rows]) if has else None
                x[role+'_long_among_misses']=sum(r[role+'_observed_late'] for r in missed) if has else None
                x[role+'_ambiguous']=sum(r[role+'_ambiguous'] for r in rows) if has else None
                x[role+'_coalesced_replies']=sum(r[role+'_coalesced'] for r in rows) if has else None
                x[role+'_duplicates']=sum(r[role+'_duplicates'] for r in rows) if has else None
            for k in ('pre_lower_us','pre_upper_us','post_lower_us','post_upper_us','conversion_width_us'):
                x['p99_'+k]=pct([r[k] for r in rows]) if k in rows[0] else None
            result.append(x)
    with (raw/'wire'/'positions.csv').open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=result[0]);w.writeheader();w.writerows(result)
if __name__=='__main__':summarize()

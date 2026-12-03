"""Reduce the issued workload and raw result files in their original shard order."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import struct
import numpy as np

PLAN=np.dtype(dict(names=['t','ordinal','conn','key','op'],formats=['<u8','<u4','<u2','<u2','u1'],offsets=[0,8,12,14,16],itemsize=24))
RESULT=np.dtype(dict(names=['attempt','written','complete','status'],formats=['<u8','<u8','<u8','u1'],offsets=[0,8,16,24],itemsize=32))
def sha(p):
    with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def quantiles(values):
    if len(values)==0:return {}
    qs=(.5,.95,.99,.999)
    ks=[math.ceil(p*len(values))-1 for p in qs];ordered=np.partition(values,ks)
    return {str(p):int(ordered[k])/1000 for p,k in zip(qs,ks,strict=True)}
def read_records(path,header,dtype):
    with path.open('rb') as f:
        head=struct.unpack(header,f.read(struct.calcsize(header)))
        if (path.stat().st_size-f.tell())%dtype.itemsize:raise ValueError('truncated records '+str(path))
        data=np.fromfile(f,dtype=dtype)
    return head,data
def analyze(plans,folder,warmup=4,*,async_tx_completion=False):
    spec=json.loads((plans/'schedule.json').read_text());g=json.loads((folder/'group.json').read_text())
    if (not g.get('shards') or len(g['shards'])!=len(spec['files']) or g['schedule_sha256']!=spec['schedule_sha256']
            or g['plan_sha256']!=sha(plans/'schedule.json')):raise ValueError('schedule/epoch identity')
    first=g['start_ns'];begin=first+warmup*10**9;elapsed=None
    global_plan=np.empty(spec['requests'],dtype=PLAN)
    ids=[];lats=[];write_lag=[];attempt_lag=[];statuses=[];ops=[];lat_ops=[]
    measured=inside=offered=sets=unique=0;validated_total=0
    n_shards=len(g['shards']);nsock=spec['arguments']['sockets']
    if (len(g['cpus'])!=n_shards or {r['shard'] for r in g['shards']}!=set(range(n_shards))
            or any(r['cpu']!=g['cpus'][r['shard']] for r in g['shards'])):raise ValueError('shard registration')
    for r in g['shards']:
        i=r['shard'];p=plans/f'shard-{i}.bin';raw=folder/f'result-{i}.bin'
        if sha(p)!=spec['files'][p.name] or sha(raw)!=r['result_sha256']:raise ValueError('raw digest drift')
        hdr,plan=read_records(p,'<8sIIIIQ',PLAN);reshead,res=read_records(raw,'<8sQ',RESULT)
        magic,shard,nsh,total,count,end=hdr
        if (magic!=b'MCUSR1\0\0' or shard!=i or nsh!=len(g['shards']) or total!=nsock or count!=len(plan) or len(res)!=count or
                reshead!=(b'MCRES1\0\0',first) or end<=warmup*10**9 or np.any(plan['op']>1) or
                np.any(plan['key']>=4096) or np.any(plan['conn']>=total) or np.any(plan['conn']%nsh!=i)
                or np.any(plan['t'][1:]<plan['t'][:-1]) or np.any(plan['t']>=end) or np.any(res['status']>2)):
            raise ValueError('invalid shard format or identity')
        if elapsed is None:elapsed=end
        elif elapsed!=end:raise ValueError('shard duration drift')
        due=plan['t']+np.uint64(first);ok=(res['status']==0);mask=due>=begin
        sent=res['attempt']>0;written=res['written']>0;completed=res['complete']>0
        if (np.any(ok & ~(sent & written & completed)) or np.any(sent & (res['attempt']<due)) or
                np.any(written & (~sent | (res['written']<res['attempt']))) or np.any(ok & (res['complete']<(res['attempt'] if async_tx_completion else res['written'])))):
            raise ValueError('noncausal timestamp')
        if np.any(plan['ordinal']>=len(global_plan)):raise ValueError('invalid ordinal')
        global_plan.view('V24')[plan['ordinal']]=plan.view('V24')
        ids.append(plan['ordinal']);offered+=count;sets+=int(np.sum(plan['op']==1));validated_total+=int(ok.sum())
        unique+=len(np.unique(plan['conn'][mask]));measured+=int(mask.sum())
        inside+=int((ok & mask & (res['complete']<first+end)).sum())
        lats.append(res['complete'][ok & mask]-due[ok & mask]);lat_ops.append(plan['op'][ok & mask])
        write_lag.append(res['written'][written & mask]-due[written & mask])
        attempt_lag.append(res['attempt'][sent & mask]-due[sent & mask]);statuses.append(res['status'][mask]);ops.append(plan['op'][mask])
    if offered!=spec['requests'] or not np.array_equal(np.sort(np.concatenate(ids)),np.arange(offered,dtype=np.uint32)):raise ValueError('global ordinals')
    if hashlib.sha256(memoryview(global_plan)).hexdigest()!=spec['schedule_sha256']:raise ValueError('cross-shard schedule bytes differ')
    dur=(elapsed-warmup*10**9)/1e9
    lat=np.concatenate(lats);lag=np.concatenate(write_lag);status=np.concatenate(statuses);op=np.concatenate(ops);lat_op=np.concatenate(lat_ops)
    if len(status)!=measured or not measured:raise ValueError('empty scoring window')
    identity=(g['before']['pid']==g['after']['pid'] and g['before']['version']==g['after']['version']=='1.6.24')
    counters={k:int(g['after'][k])-int(g['before'][k]) for k in ('cmd_get','cmd_set','get_hits','get_misses','evictions')}
    expected=dict(cmd_get=offered-sets,cmd_set=sets,get_hits=offered-sets,get_misses=0,evictions=0)
    realized=measured/dur;pace=float(np.sum(lag<=20_000)/measured);q=quantiles(lat)
    failures=int((status!=0).sum());actual=inside/dur
    qualifies=bool(g['complete'] and validated_total==offered and failures==0 and counters==expected and identity and
                   pace>=.99 and q.get('0.99',math.inf)<=200 and inside>=.98*measured)
    physical=not g.get('vm',True) and not g.get('diagnostic',True) and g.get('boot')=='02ba7db3-2e78-4005-91de-e9711f73217c' and g.get('service')==['10.10.1.1',44251]
    fixed=(warmup==4 and elapsed==12*10**9 and nsock==1200 and n_shards in (4,8,12)
           and g['cpus']==list(range(16-n_shards,16)) and spec['arguments']['shards']==n_shards
           and int(g['ready_stats']['curr_connections'])-int(g['before']['curr_connections'])==nsock)
    return dict(numerical_gate=qualifies,ordinary_physical=physical,fixed_shape=fixed,schedule_sha256=spec['schedule_sha256'],plan_sha256=g['plan_sha256'],group_sha256=sha(folder/'group.json'),
                binary_sha256=g['binary_sha256'],warmup_seconds=warmup,seconds=dur,total_scheduled=offered,
                total_validated=validated_total,measured_scheduled=measured,distinct_measured_sockets=unique,
                scheduled_get=int((op==0).sum()),scheduled_set=int((op==1).sum()),validated=len(lat),failure_count=failures,
                timeouts=int((status==1).sum()),errors=int((status==2).sum()),completed_by_end=inside,
                achieved_ops_s=actual,realized_offered_ops_s=realized,achieved_fraction=inside/measured,
                latency_us=q,get_latency_us=quantiles(lat[lat_op==0]),set_latency_us=quantiles(lat[lat_op==1]),
                write_lag_us=quantiles(lag),attempt_lag_us=quantiles(np.concatenate(attempt_lag)),write_within_20us=pace,
                external=counters,external_ok=identity and counters==expected,qualifies=bool(qualifies and physical and fixed))
if __name__=='__main__':
    ap=argparse.ArgumentParser();ap.add_argument('plans',type=Path);ap.add_argument('group',type=Path);ap.add_argument('output',type=Path);ap.add_argument('--warmup',type=int,default=4)
    a=ap.parse_args();a.output.write_text(json.dumps(analyze(a.plans,a.group,a.warmup),indent=2,allow_nan=False)+'\n')

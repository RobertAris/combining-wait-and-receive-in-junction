"""Reconstruct the original D14 and D24 boundary criteria from all scheduled multicore rows."""
import argparse,hashlib,json,math,struct
from pathlib import Path
import numpy as np
NS=10**9
DT=np.dtype([('release','<u8'),('send','<u8'),('complete','<u8'),('bytes','<u4'),('status','<u4')])
def rank(array,quantile):
    i=math.ceil(len(array)*quantile)-1;return int(np.partition(array,i)[i])
def read(d):
    j=json.loads((d/'trial.json').read_text());raw=d/'client/raw';m=json.loads((raw/'metadata.json').read_text())
    rate=j['rate'];assert m['generator']=='sharded-spin-poll' and m['config']['rate']==rate and m['config']['size']==j['size'] and m['config']['registered']==256 and m['config']['active']==64
    assert m['environment']['platform']=='linux' and not m['environment']['socketpair_fixture']
    result=dict(id=j['ident'],mode=j['mode'],size=j['size'],rate=rate,server_exit=j['server_exit'],client_exit=j['client_exit'],complete=m['complete'],errors=m['errors'],library=m['hashes']['library_sha256'])
    stage=json.loads((d.parent/'client-stage.json').read_text())
    expected={'library_sha256':'library','producer_sha256':'client.py','fast_client_sha256':'fast_client.py','echo_client_sha256':'echo_client.py'}
    assert all(m['hashes'][k]==stage[v] for k,v in expected.items())
    if not m['complete'] or j['server_exit']!=0 or j['client_exit']!=0:result['valid']=False;return result
    assert m['control_complete'] and [p['name'] for p in m['phases']]==['warmup','measure']
    assert all(w['startup_placement']=={'cpu':2+k,'affinity':[2+k]} for k,w in enumerate(m['workers']))
    last=0
    for phase,count in zip(m['phases'],[j['warmup'],j['count']],strict=True):
        epoch=phase['epoch_ns'];assert last<=epoch and phase['count']==count and len(phase['shards'])==8
        seconds=count//rate;assert seconds*rate==count
        intended=np.empty(count,dtype=np.int64);during=np.empty_like(intended);release_delay=np.empty_like(intended);complete_offsets=np.empty_like(intended)
        last=epoch
        for k,x in enumerate(phase['shards']):
            buf=(raw/x['file']).read_bytes();assert hashlib.sha256(buf).hexdigest()==x['sha256'] and x['shard_id']==k and x['result']==0 and x['malformed_ok_rows']==0
            data=np.frombuffer(buf,dtype=DT);assert len(data)==count//8 and np.all(data['status']==1) and np.all(data['bytes']==j['size'])
            for name in ('placement_before','placement_after'):
                assert x[name]['affinity']==[2+k] and x[name]['cpu']==2+k
            when=epoch+np.arange(k,count,8,dtype=np.int64)*NS//rate
            rel=data['release'].astype(np.int64);sent=data['send'].astype(np.int64);done=data['complete'].astype(np.int64)
            assert np.all((when<=rel)&(rel<=sent)&(sent<=done))
            intended[k::8]=done-when;during[k::8]=done-rel;release_delay[k::8]=rel-when;complete_offsets[k::8]=done-epoch
            st=x['engine_stats'];assert st['start_ns']==epoch and st['elapsed_ns']>=int((done-epoch).max())
            last=max(last,epoch+st['elapsed_ns'])
        if phase['name']=='measure':
            lat=rank(intended,.99);rlat=rank(during,.99);elapsed=last-epoch
            bins=np.bincount(complete_offsets//NS,minlength=seconds)[:seconds];streak=longest=0
            for n in bins[1:-1]:
                streak=(streak+1 if int(n)*100<98*rate else 0);longest=max(longest,streak)
            reaches=100*count*NS>=98*rate*elapsed;timely=20*(lat-rlat)<=max(40000,lat)
            result.update(valid=True,measured=count,achieved=count*NS/elapsed,elapsed_ns=elapsed,within_rate=bool(reaches),p99_us=lat/1000,release_p99_us=rlat/1000,shift_us=(lat-rlat)/1000,allowance_us=max(40000,lat)/20000,timely=bool(timely),release_lag_p999_us=rank(release_delay,.999)/1000,interior_shortfall_streak=longest,completed_by_second=bins.tolist(),after=int(np.sum(complete_offsets//NS>=seconds)),sustainable=bool(reaches and longest<2),adverse=bool(not reaches and longest>=2))
    if j['mode']=='linux':
        peer=json.loads((d/'server/peer/summary.json').read_text());assert peer['complete'] and not peer['errors'] and peer['client_eof_verified']
        cfg=peer['config'];assert all(cfg[k]==v for k,v in {'bind':'10.10.1.1','port':j['port'],'listening_port':j['port'],'registered':256,'active':64,'size':j['size'],'warmup':j['warmup'],'count':j['count'],'worker_cpus':list(range(2,10)),'require_peer_eof':True}.items())
        assert sorted(w['connection'] for w in peer['workers'])==list(range(64))
        for w in peer['workers']:
            idx=w['connection'];frames=lambda count:(count+63-idx)//64
            warm,meas=frames(j['warmup']),frames(j['count'])
            assert w['warmup_frames']==warm and w['measured_frames']==meas and (warm+meas)*j['size']==w['expected_bytes']==w['echoed_bytes']
            assert not w['error'] and w['exit_code']==0 and w['assigned_cpu']==2+idx%8 and w['actual_affinity']==[2+idx%8]
        result['within_rate']=bool(.98*rate<=result['achieved']<=1.02*rate)
    else:
        host=json.loads((d/'server/server/host.json').read_text());assert host['complete'] and not host['errors']
        log=(d/'server/server/server.log').read_text();assert all(z in log for z in ('directpath enabled','selected queue steering mode','0000:41:00.0','LISTENING '+str(j['port'])))
        report=next(json.loads(line) for line in log.splitlines() if line.startswith('{"mode"'));assert report['mode']==j['mode'] and report['warmup_completed']==j['warmup'] and report['measured_completed']==j['count'] and report['errors']==0
        result.update(guest_cpu_us=(report['cpu_end_ns']-report['cpu_start_ns'])/j['count']/1000,runtime_cpu_us=host['runtime_cpu_ns']/j['count']/1000,iokernel_cpu_us=host['iokernel_cpu_ns']/j['count']/1000)
    return result
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('trial',type=Path);a=p.parse_args();r=read(a.trial);(a.trial/'analysis.json').write_text(json.dumps(r,indent=2)+'\n');print({k:r.get(k) for k in ('id','valid','within_rate','timely','adverse','p99_us')})

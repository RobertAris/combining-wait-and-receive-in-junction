"""Reconstruct per-batch hold times and normal RX allocation occupancy from the diagnostic guest."""
import csv,hashlib,json,math,statistics,sys
from pathlib import Path
from run_trials import repo,run_study

def rank(values,p):
    return sorted(values)[math.ceil(len(values)*p)-1]
def main():
    root=Path(sys.argv[1]); dest=Path(sys.argv[2]);dest.mkdir(parents=True,exist_ok=False)
    cases=json.loads((root/'study.json').read_text())['cases'];plans=json.loads((root/'commands.json').read_text())
    if len(cases)!=40 or len(plans)!=40:raise ValueError('study requires 40 diagnostic trials')
    outcomes=[]
    for c,t in zip(cases,plans,strict=True):
        folder=root/'runs'/c['id'];assert run_study.can_resume(folder,c,t) and any(x.endswith('/bench/echo-server-diagnostic') for x in t['server_argv'])
        body=(folder/'server/server.log').read_text()
        assert all(x in body for x in ('selected queue steering mode','0000:41:00.0'))
        assert 'mtu: 1500' in ' '.join(body.split())
        stats=[json.loads(s.removeprefix('LEASE_STATS ')) for s in body.splitlines() if s.startswith('LEASE_STATS ')]
        assert len(stats)==1 and stats[0]['hold_us']==c['hold_us'] and stats[0]['mode']==c['variant']
        s=stats[0];tags={0:[],1:[]}
        for line in body.splitlines():
            if not line.startswith('DIAG,'):continue
            tag,small,large,payload,backing,acquired,hs,he,rs,released=map(int,line.split(',')[1:])
            assert tag in (0,1) and acquired<=hs<=he<=rs<=released and payload>0 and 0<=small+large<=8
            assert (0<small+large and backing>=payload) if c['variant']=='borrow' else (small==large==backing==0)
            tags[tag].append((small,large,payload,backing,he-hs,rs-acquired,released-rs))
        allrows=tags[0]+tags[1]
        assert len(allrows)==s['data_batches'] and sum(r[2] for r in allrows)==s['bytes']
        assert max(r[2] for r in allrows)==s['max_batch_payload'] and max(r[3] for r in allrows)==s['max_batch_backing']
        for tag,count in [(0,c['warmup']),(1,c['count'])]:
            data=tags[tag]
            assert sum(r[2] for r in data)==count*c['size']
            small=sum(r[0] for r in data);large=sum(r[1] for r in data)
            timing=dict()
            for i,key in [(4,'hold_call'),(5,'acquire_to_release_start'),(6,'release_call')]:
                vals=[r[i] for r in data]
                timing[key+'_p50_ns']=rank(vals,.5);timing[key+'_p99_ns']=rank(vals,.99);timing[key+'_max_ns']=max(vals)
            outcomes.append(dict(case=c['id'],block=c['block'],size=c['size'],mode=c['variant'],hold_us=c['hold_us'],phase=['warmup','measure'][tag],echoes=count,batches=len(data),batches_per_echo=len(data)/count,
                small_spans=small,large_spans=large,peak_payload=max(r[2] for r in data),peak_head_extent=max(r[3] for r in data),
                peak_associated_slot_bytes=max(256*r[0]+1792*r[1] for r in data),peak_normal_rx_slot_bytes=max(1792*r[1] for r in data),**timing))
    with (dest/'diagnostic-trials.csv').open('x',newline='') as f:
        w=csv.DictWriter(f,fieldnames=outcomes[0]);w.writeheader();w.writerows(outcomes)
    metadata=dict(trials=40,clock='guest CLOCK_MONOTONIC',counting='Positive data batches; acquisition timestamp follows syscall, release_start precedes actual release (copied: same matched program point). Normal 1500 MTU regular mlx5 RX; 256/1792 nominal occupied allocator slots, without a claim on exclusive RSS or physical pages. See retention.md and hardware witness.',measured_frames=sum(r['echoes'] for r in outcomes if r['phase']=='measure'),measured_bytes=sum(r['echoes']*r['size'] for r in outcomes if r['phase']=='measure'))
    (dest/'method.json').write_text(json.dumps(metadata,indent=2)+'\n')
    print(metadata['trials'],metadata['measured_frames'])
if __name__=='__main__':main()

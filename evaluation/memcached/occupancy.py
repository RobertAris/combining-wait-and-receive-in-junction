"""Match charged CPU time to server-clock samples inside the sender's scored interval."""
from bisect import bisect_left, bisect_right
import json
from pathlib import Path
import sys
import numpy as np

REPO=Path(__file__).resolve().parents[2]
OPS=REPO/'artifacts/memcached-load/ops'
sys.path.insert(0,str(REPO/'applications/memcached'))
sys.path.insert(0,str(OPS))
import lan_witness
from metrics import RESULT

NS=10**9
def bounds(observations, stamps, row):
    left=bisect_left(stamps,row['before_ns'])-1
    right=bisect_right(stamps,row['after_ns'])
    if left<0 or right>=len(stamps):return None
    return [observations[left]['client_before_ns'],observations[right]['client_after_ns']]

def windows(args, server, clock):
    session=lan_witness.Session(args['id'],args['token'],args.get('witness_seconds',27))
    observations, hashes=lan_witness.verify_transcripts(session,clock/'clock.jsonl',server/'clock.jsonl')
    stamps=[row['server_ns'] for row in observations]
    raw=[json.loads(line) for line in (server/'cpu.jsonl').read_text().splitlines()]
    assert raw[-1]['kind']=='stop' and raw[-1]['seq']==len(raw)-1
    all_rows=raw[:-1]
    identity=all_rows[0]['threads']
    assert [row['seq'] for row in all_rows]==list(range(len(all_rows)))
    assert all(row['threads']==identity and row['boot']==lan_witness.HOSTS['server'].boot for row in all_rows)
    rows=[(row,bounds(observations,stamps,row)) for row in all_rows]
    rows=[(row,cut) for row,cut in rows if cut]
    role={t:fields['role'] for t,fields in identity.items()}
    assert len([t for t in role if role[t]=='foreground'])==1 and len([t for t in role if role[t]=='ias_poll'])==1
    def cpu_window(begin,end):
        selected=[(r,b) for r,b in rows if b[0]>=begin and b[1]<=end]
        if len(selected)<2:raise ValueError('insufficient clock-covered CPU observations')
        (first,l),(last,h)=selected[0],selected[-1]
        elapsed=[last['before_ns']-first['after_ns'],last['after_ns']-first['before_ns']]
        assert 0<elapsed[0]<=elapsed[1]
        charge={r:0 for r in role.values()}
        for tid,k in role.items():
            delta=last['run_ns'][tid]-first['run_ns'][tid]
            assert delta>=0
            charge[k]+=delta
        return dict(charged_ns=charge,duration_ns_bounds=elapsed,
                    server_begin_ns=[first['before_ns'],first['after_ns']],
                    server_end_ns=[last['before_ns'],last['after_ns']],
                    client_begin_ns=l,client_end_ns=h,
                    pct={k:100*v/(sum(elapsed)/2) for k,v in charge.items()},
                    pct_bounds={k:[100*v/elapsed[1],100*v/elapsed[0]] for k,v in charge.items()})
    return cpu_window, hashes

def reduce(args, server, client, clock):
    start=json.loads((client/'group.json').read_text())['start_ns']
    cpu_window,hashes=windows(args,server,clock)
    result=cpu_window(start+4*NS,start+12*NS)
    result['seconds']=[cpu_window(start+i*NS,start+(i+1)*NS) for i in range(4,12)]
    # Only count full, validated replies. Extremal causal endpoint choices bound the denominator.
    l,h=result['client_begin_ns'],result['client_end_ns']
    counts=[0,0]
    group=json.loads((client/'group.json').read_text())
    for shard in group['shards']:
        raw=np.memmap(client/f"result-{shard['shard']}.bin",mode='r',dtype=RESULT,offset=16)
        t=raw['complete'];valid=raw['status']==0
        for i,(low,hi) in enumerate([(l[1],h[0]),(l[0],h[1])]):
            counts[i]+=int(np.count_nonzero(valid&(t>=low)&(t<hi)))
    result['covered_reply_bounds']=counts
    result['cpu_us_per_reply_bounds']={k:([v/counts[1]/1000,v/counts[0]/1000] if counts[0] else None) for k,v in result['charged_ns'].items()}
    result['witness_sha256']=hashes
    return result

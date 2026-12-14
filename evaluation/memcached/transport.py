"""Count retransmissions on verified data sockets between two retained diagnostic snapshots."""
import gzip
import json

from replay_case import require
from tcp_snapshot import parse_snapshot

def socket_counters(clock, group, ident):
    path=clock/'transport.json.gz'
    if not path.is_file():return None
    with gzip.open(path,'rt') as f:raw=json.load(f)
    start=group['start_ns']; first,last=raw['samples']
    require(raw['case']==ident and raw['boot']==group['boot'] and raw['start_ns']==start,'transport identity')
    require(start+4*10**9<=first['before']<=first['after']<last['before']<=last['after']<start+12*10**9,
            'transport scan outside the measurement window')
    shards={q['pid']:q['start_ticks'] for q in group['shards']}
    samples=[]
    for obj in (first,last):
        require({int(k):v for k,v in obj['generations'].items()}==shards,'socket owner incarnation')
        rows=parse_snapshot(obj['ss'],'10.10.1.2')
        require(len(rows)==1200 and {r['pid'] for r in rows.values()}==set(shards),'data socket count')
        samples.append(rows)
    a,b=samples
    require(a.keys()==b.keys(),'source ports changed')
    deltas=[]
    for port,x in a.items():
        y=b[port]
        require((x['pid'],x['inode'])==(y['pid'],y['inode']),'socket replaced')
        delta=y['total_retrans']-x['total_retrans'];require(delta>=0,'decreasing TCP counter')
        deltas.append(delta)
    return dict(sockets=len(deltas),with_retransmits=sum(x>0 for x in deltas),retransmitted_segments=sum(deltas),
                max_per_socket=max(deltas),ss_version=raw['version'],
                duration_ns_bounds=[last['before']-first['after'],last['after']-first['before']])

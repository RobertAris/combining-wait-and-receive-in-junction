"""Join server-clock TCP receive events to validated CPU ownership and client packet counts."""
import argparse
from collections import Counter
import io
import json
import math
from pathlib import Path
import tarfile

from configs import OUT, raw
from core_trace import HEADER, SWITCH, COMPACT
from rx_client import reconstruct
from trace_analysis import summarize_case


def parse_switches(lines):
    for line in lines:
        if not line.strip():continue
        match=HEADER.fullmatch(line.rstrip('\n'))
        if not match:raise ValueError('unparsed scheduler record')
        _,_,cpu,sec,ns,event,detail=match.groups()
        owners=SWITCH.search(detail) or COMPACT.fullmatch(detail)
        if int(cpu)!=4 or event!='sched:sched_switch' or not owners:
            raise ValueError('unexpected event in scheduler stream')
        yield (int(sec)*10**9+int(ns), *map(int,owners.groups()))


def classify_visits(switches, packets, fg, worker, left, right, ports):
    """Count complete foreground visits, classifying all observed receives in each."""
    classes=Counter()
    durations=Counter()
    interruptions=Counter()
    counts={p:Counter() for p in ports}
    event=next(packets,None)
    start=owner=previous_nonidle=None
    seen=set()
    worker_before=False
    open_interruption=None
    for stamp,prev,nxt in switches:
        if start is not None and (stamp<start or prev!=owner):
            raise ValueError('switches discontinuous')
        while event is not None and event['monotonic_ns']<stamp:
            when=event['monotonic_ns']
            if start is None or when<=start or owner!=fg or event['tid']!=fg or event['cpu']!=4:
                raise ValueError('TCP receive timestamp outside its foreground visit')
            pkt=event['packet'];port=pkt['sport']
            if port not in ports:
                seen.add('other_socket')
            else:
                stats=counts[port]
                stats['packets']+=1;stats['payload_bytes']+=pkt['payload']
                stats['pure_acks']+=pkt['pure_ack']
                if left<=when<right and pkt['payload']:
                    stats['overlap_payload_bytes']+=pkt['payload']
                seen.add('ack' if pkt['pure_ack'] else 'data' if pkt['payload'] else 'control')
            event=next(packets,None)
        # A switch on each side is necessary to assign a complete visit.
        if start is not None and prev==fg and left<=start<=stamp<=right:
            category='no_observed_tcp_receive' if not seen else ('ack_only' if seen=={'ack'} else
                     'with_payload' if 'data' in seen else 'control_or_other')
            classes[category]+=1;durations[category]+=stamp-start
            if worker_before:
                if nxt==worker:interruptions[category]+=1
                elif nxt==0:open_interruption=category
        elif open_interruption is not None:
            if prev==0 and nxt==worker and stamp<=right:
                interruptions[open_interruption]+=1
            open_interruption=None
        if prev!=0:previous_nonidle=prev
        if nxt==fg:worker_before=previous_nonidle==worker
        seen=set();start=stamp;owner=nxt
    if event is not None:
        raise ValueError('TCP receive stream extends past CPU ownership')
    return dict(visits=dict(classes),foreground_ns=dict(durations),worker_interrupted_visits=dict(interruptions),
                full_captured_receives={str(p):dict(v) for p,v in counts.items()})


def analyze(name):
    folder=OUT/'traces'/name
    budget=summarize_case(folder)
    endpoint=reconstruct(OUT/'rx-client'/name,raw/'capacity'/name)
    wire={r['client_port']:r for r in endpoint['connections']}
    left,right=budget['left_ns'],budget['right_ns']
    if right-left!=budget['window_ns']:raise ValueError('inconsistent overlap')
    # Two independent readers preserve streaming behavior and file offsets.
    with tarfile.open(folder/'host.tar.gz') as a,tarfile.open(folder/'host.tar.gz') as b:
        proof=json.load(a.extractfile('./receipt.json'))
        if proof['mode']!='tcp' or not proof['ok'] or proof['errors']:raise ValueError('rejected TCP trace')
        def checked_packets():
            from tcp_event import classify
            last=-1
            for line in a.extractfile('./tcp/events.jsonl'):
                row=json.loads(line)
                if (row['packet']!=classify(row) or row['tgid']!=proof['tgid']
                        or row['monotonic_ns']<last):
                    raise ValueError('inconsistent TCP event identity, fields or clock')
                last=row['monotonic_ns']
                yield row
        switches=parse_switches(io.TextIOWrapper(b.extractfile('./switches/decode.stdout')))
        stats=classify_visits(switches,checked_packets(),budget['fg_tid'],budget['be_tid'],left,right,set(wire))
    gaps=[]
    for port,flow in wire.items():
        server=stats['full_captured_receives'][str(port)]
        client_bytes=sum(r['payload']*r['count'] for r in flow['packet_counts'] if r['direction']==0)
        server['client_observed_payload_bytes']=client_bytes
        server['client_pure_acks']=flow['pure_client_acks']
        server['payload_byte_difference']=server.get('payload_bytes',0)-client_bytes
        server['ack_difference']=server.get('pure_acks',0)-flow['pure_client_acks']
        if not server.get('overlap_payload_bytes') or server['payload_byte_difference']:
            gaps.append(f'port {port} lost measured data coverage')
        if not flow['pure_client_acks'] or abs(server['ack_difference'])>max(3,math.ceil(.01*flow['pure_client_acks'])):
            gaps.append(f'port {port} has unmatched pure ACK counts')
    coverage=stats.pop('full_captured_receives')
    return dict(case=name,budget=budget,wire=endpoint,full_captured_receives=coverage,
                coverage_ok=not gaps,coverage_gaps=gaps,attribution=stats if not gaps else None)


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('case');p.add_argument('output',type=Path);a=p.parse_args()
    result=analyze(a.case)
    a.output.write_text(json.dumps(result,indent=2)+'\n')

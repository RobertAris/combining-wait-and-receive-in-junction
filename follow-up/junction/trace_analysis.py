"""Reconstruct CPU4 ownership in simultaneous verified worker/cache trace windows."""
import argparse
import csv
import io
import json
import tarfile
from pathlib import Path

from configs import OUT, raw
from core_trace import HEADER, PC
from residency import describe
from study import expected, verified_guest, witness
from trace_window import check_trace_epoch, epoch_ticks
from configs import MODES
from remote_trial import sha


def json_member(tar, name):
    return json.load(tar.extractfile('./'+name))


def summarize_case(folder):
    name=folder.name
    kind=json.loads((folder/'receipt.json').read_text())['mode']
    if kind not in ('switches','sample','tcp'):raise ValueError('unknown trace collection mode')
    mode=next(m for m in MODES if '-'+m+'-' in name)
    quiet=name.endswith('-quiet')
    if not quiet and not name.endswith('-co'):
        raise ValueError('simultaneous worker evidence required')
    if quiet:
        quiet_proof=json.loads((OUT/'quiet-controls'/name/'cache.json').read_text())
        identity=quiet_proof['epoch']
        if not witness(quiet_proof['before'],quiet_proof['after'],0):
            raise ValueError('quiet cache saw service activity')
    else:
        d=raw/'capacity'/name
        identity=json.loads((d/'provenance.json').read_text())['services'][0]
        counts=json.loads((d/'counts.json').read_text())
        if counts['n']!=96000 or not witness(counts['before'],counts['after'],96000):
            raise ValueError('incomplete service accounting')
    ep=raw/identity['epoch']
    ready=json.loads((ep/'verified-server.json').read_text())
    if sha(ep/'verified-server.json')!=identity['receipt_sha256']:
        raise ValueError('changed service manifest')
    with tarfile.open(ep/'host.tar.gz') as t:
        ticks=epoch_ticks(json_member(t,'process-maps.json'),ready,identity['pid'])
    worker_folder=raw/'ias/guests'/name
    work=verified_guest(name,expected(MODES[mode][0]))
    with tarfile.open(worker_folder/'evidence.tar.gz') as t:
        child=json_member(t,'receipt.json')
        worker_tid=child['child']['pid'];start=child['child']['start_ticks']
        samples=[json.loads(row) for row in t.extractfile('./samples.jsonl')]
        if not all(v['worker']['pid']==worker_tid and v['worker']['start_ticks']==start
                   and v['cpus']==[4] for v in samples):
            raise ValueError('worker TID or CPU changed')
        guest_cpu=child['work']['guest_thread_cpu_span_ns']
    left,right=work['first_verified_ns'],work['last_verified_ns']
    if not quiet:
        lo,hi=json.loads((d/'analysis.json').read_text())['common_server_window_ns']
        if not lo<work['host_start_ns']<=left<right<=work['host_end_ns']<hi:
            raise ValueError('worker was not within cache window')
    with tarfile.open(folder/'host.tar.gz') as t:
        receipt=json_member(t,'receipt.json')
        if not receipt['ok'] or receipt['errors'] or receipt!=json.loads((folder/'receipt.json').read_text()):
            raise ValueError('trace was rejected or custody changed')
        check_trace_epoch(receipt,ready,name,ticks,kind)
        fg=receipt['lc_start']['cpu4_kthread']['tid']
        if receipt['lc_end']['cpu4_kthread']['tid']!=fg:
            raise ValueError('foreground kthread changed')
        if not receipt['window']['start_ns']<=left<right<=receipt['window']['end_ns']:
            raise ValueError('simultaneous window extends beyond recording')
        stream=io.TextIOWrapper(t.extractfile('./switches/decode.stdout'),encoding='utf-8')
        summary=describe(stream,left,right,fg,worker_tid)
        span=right-left
        out=dict(case=name,mode=mode,quiet=quiet,window_ns=span,left_ns=left,right_ns=right,fg_tid=fg,be_tid=worker_tid,
                 switches_per_second=summary['switches_in_window']*1e9/span,
                 handoffs_fg_be_direct=summary['lc_to_worker_direct'],
                 handoffs_fg_idle_be=summary['lc_to_worker_idle_gaps'],
                 handoff_idle_core_upper=summary['lc_to_worker_idle_ns']/span,
                 work_mib_host_s=work['host_mib_s'], work_mib_guest_cpu_s=work['verified_bytes']*1e9/(2**20*guest_cpu),
                 **{key+'_fraction':value/span for key,value in summary['residency_ns'].items()})
        if kind=='sample':
            from collections import Counter
            counter=Counter()
            for line in io.TextIOWrapper(t.extractfile('./sample/decode.stdout'),encoding='utf-8'):
                if not line.strip():continue
                m=HEADER.fullmatch(line.rstrip('\n'))
                if not m:raise ValueError('unexpected PC row')
                _,tid,cpu,sec,ns,event,detail=m.groups()
                stamp=int(sec)*10**9+int(ns)
                if event not in ('cpu-clock:u','cpu-clock') or int(cpu)!=4:
                    raise ValueError('unexpected PC source')
                if left<=stamp<right and int(tid)==fg:
                    match=PC.fullmatch(detail)
                    if not match:raise ValueError('unexpected PC format')
                    counter[match[2].strip(),match[3]]+=1
            out['fg_samples']=sum(counter.values())
            out['fg_pc_top']=json.dumps([[s,d,n] for (s,d),n in counter.most_common(12)])
        return out


def main():
    p=argparse.ArgumentParser()
    p.add_argument('output',type=Path)
    p.add_argument('folders',nargs='+',type=Path)
    a=p.parse_args()
    rows=[summarize_case(d) for d in a.folders]
    fields=list(dict.fromkeys(key for row in rows for key in row))
    with a.output.open('w',newline='') as stream:
        writer=csv.DictWriter(stream,fields);writer.writeheader();writer.writerows(rows)


if __name__=='__main__':main()

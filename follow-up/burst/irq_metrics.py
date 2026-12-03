"""Readback of actual driver queues and local IRQs, paired with per-arm GET outcomes."""
import csv
import json
from pathlib import Path
from remote_trial import raw,dump
from quick import summarize
from queue_policy import delta
def read(path):return json.loads(path.read_text())
def analyze():
    out=raw/'irq-placement';rows=[]
    for c in read(out/'manifest.json'):
        j=c['trial'];d=raw/c['folder'];g=j['gap_us'];flow=c['mode']=='flow'
        before=read(d/f'before-{g}.json');after=read(d/f'after-{g}.json')
        a=before['samples']['observed'];b=after['samples']['observed'];v=delta(a,b)
        number=v['rx_packets']['4'];total=sum(v['rx_packets'].values());count=v['irq_counts_by_cpu']
        irq4=count['155']['CPU4']
        stable=a['invariants']==b['invariants']
        if flow:
            journal=read(d/'journal.json')
            stable=(stable and journal['complete'] and 'treatment_drift' not in journal and bool(journal['installed_digest'])
                    and all(s['rules']['exact_digest']==journal['installed_digest'] for s in (a,b)) and all(s['ntuple']=='on' for s in (a,b)))
        else:stable=stable and not a['rules']['filters'] and not b['rules']['filters']
        metric=summarize(raw/j['raw'])
        for arm,q in metric['arms'].items():
            rows.append(dict(mode=c['mode'],block=j['block'],gap=g,arm=arm,stable=stable,queue4_rx=number,total_rx=total,
                             queue4_fraction=number/total if total else None,cpu4_irq155=irq4,**q))
    with (out/'blocks.csv').open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=rows[0]);w.writeheader();w.writerows(rows)
if __name__=='__main__':analyze()

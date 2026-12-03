"""Reproduce the location of missed 200 µs GETs in fixed Junction burst schedules."""
import argparse
from collections import defaultdict
import csv
from pathlib import Path

from configs import raw, MODES
from study import expected, percentile, verified_guest, thresholds
from summary_tables import table


def positions(row, worker):
    trial=raw/'capacity'/row['case']
    lo,hi,last=thresholds(trial,worker)
    spans=defaultdict(list);bad=defaultdict(int)
    with (trial/'0.csv').open() as stream:
        for r in csv.DictReader(stream):
            pos=int(r['position']);start=int(r['intended_ns']);write=int(r['write_ns']);end=int(r['completion_ns'])
            if pos not in range(1,9):raise ValueError('unexpected burst position')
            for group in (('full','overlap') if lo<=start<hi else ('full',)):
                key=(group,pos)
                if r['status']!='ok' or (group=='overlap' and end>=last):
                    bad[key]+=1
                else:
                    if not start<=int(r['release_ns'])<=write<=end:raise ValueError('invalid client clock')
                    spans[key].append((end-start,write-start,end-write))
    out=[]
    for (group,pos),vals in sorted(spans.items()):
        failed=bad[group,pos]
        # Threshold policy retains incomplete scheduled responses as misses.
        misses=[v for v in vals if v[0]>200000]
        def p99(index):
            delays=[v[index] for v in vals]
            if index==0:delays.extend([float('inf')]*failed)
            return percentile(delays)/1000
        out.append(dict(case=row['case'],mode=row['mode'],treatment=row.get('treatment') or row['mode'],
                        block=row['block'],window=group,position=pos,scheduled=len(vals)+failed,failed=failed,
                        late_completed=len(misses),latency_p99_us=p99(0),write_delay_p99_us=p99(1),
                        post_write_p99_us=p99(2),late_also_post_write=sum(v[2]>200000 for v in misses)))
    if len(out)!=16:raise ValueError('missing burst positions')
    return out


def main():
    p=argparse.ArgumentParser();p.add_argument('output',type=Path);p.add_argument('csvs',nargs='+',type=Path);a=p.parse_args()
    total=[]
    for path in a.csvs:
        with path.open() as stream:
            for r in csv.DictReader(stream):
                if r['co']!='True':continue
                g=verified_guest(r['case'],expected(MODES[r['mode']][0]))
                total.extend(positions(r,g))
    table(a.output,total)


if __name__=='__main__':main()

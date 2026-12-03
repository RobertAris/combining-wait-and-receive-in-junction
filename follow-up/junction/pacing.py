"""Count when the generator entered send and completed the first GET write in a burst."""
import csv
from study import thresholds


def first_writes(co, alone, guest):
    start, stop, _=thresholds(co,guest)
    out=[]
    counters=[[dict(n=0,release=0,written=0) for _ in range(2)] for _ in range(2)]
    with (co/'0.csv').open() as f,(alone/'0.csv').open() as g:
        for x,y in zip(csv.DictReader(f),csv.DictReader(g),strict=True):
            if any(x[k]!=y[k] for k in ('ordinal','position','offset_ns','conn','key')):
                raise ValueError('paired raw ordinal or schedule mismatch')
            if x['position']!='1':continue
            overlap=start<=int(x['intended_ns'])<stop
            for role,row in enumerate((x,y)):
                origin=int(row['intended_ns'])
                times={k:int(row[v])-origin for k,v in (('release','release_ns'),('written','write_ns'))}
                for subset in range(1+overlap):
                    bucket=counters[role][subset];bucket['n']+=1
                    for k,v in times.items():bucket[k]+=0<=v<=10000
    for whole,sub in counters:
        if not whole['n'] or not sub['n']:raise ValueError('missing first GETs')
        out.append(dict(full_n=whole['n'],overlap_n=sub['n'],full_write=whole['written']/whole['n'],
                        full_release=whole['release']/whole['n'],overlap_write=sub['written']/sub['n'],
                        overlap_release=sub['release']/sub['n']))
    return out

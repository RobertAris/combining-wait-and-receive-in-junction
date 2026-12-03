"""Calibration summaries retaining scheduled rows and marking unresolved quantiles."""
import csv,math
from collections import defaultdict
def pct(data,frac=.99):
    return sorted(data)[math.ceil(len(data)*frac)-1] if data else math.inf
def summarize(path):
    by=defaultdict(list);primers={};all_lat=[];errors=0
    with path.open(newline='') as f:
        for row in csv.DictReader(f):
            arm=row['arm'];pos=int(row['position']);cycle=int(row['cycle']);i=int(row['intended_ns']);r=int(row['release_ns']);c=int(row['completion_ns'])
            if row['status']=='ok':
                assert 0<i<=r<=int(row['write_ns'])<=c
                latency=(c-i)/1000;lag=(r-i)/1000
            else:latency=lag=math.inf;errors+=1
            all_lat.append(latency)
            if pos==-1:primers[cycle]=c
            if pos==1:by[arm].append((latency,lag,0<primers[cycle]<=i))
    def val(v):return v if math.isfinite(v) else None
    return dict(errors=errors,total=len(all_lat),all_p99_us=val(pct(all_lat)),arms={arm:dict(n=len(vals),p99_us=val(pct([v[0] for v in vals])),release_lag_p99_us=val(pct([v[1] for v in vals])),released_within_10us=sum(v[1]<=10 for v in vals)/len(vals),precursor_drained=sum(v[2] for v in vals)/len(vals)) for arm,vals in by.items()})

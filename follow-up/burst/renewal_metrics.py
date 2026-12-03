"""Replay generated schedules, closed service launches, validated GETs and overlapping useful work."""
import csv
import json
import math
import tempfile
from pathlib import Path
from capacity_analysis import analyze_compressor, common_window, read_clock
from compare_capacity import check_files, digest, read

def verified(root,folder,builder):
    info=check_files(root,folder)
    group=read(folder/'group-result.json'); source=read(folder/'group.json')
    prov=read(folder/'provenance.json')
    if (len(info['services'])!=1 or group['reason']!='completed' or group['exits']!=[0]
        or info['client_exit']!=0 or group['items']!=source['items']):raise ValueError('client group identity '+folder.name)
    item=group['items'][0];g=info['services'][0]
    sched=folder/g['schedule'];obs=folder/g['raw']
    if digest(sched)!=item['schedule_sha256'] or g['port']!=item['port'] or g['port']!=prov['services'][0]['port']:raise ValueError('schedule identity')
    with tempfile.TemporaryDirectory() as temp:
        expected=Path(temp)/'schedule.tsv';builder(expected)
        if digest(expected)!=digest(sched):raise ValueError('regenerated schedule differs '+folder.name)
    start=end=None; rows=[]
    with sched.open() as planned,obs.open() as actual:
        want=csv.DictReader(planned,delimiter='\t'); got=csv.DictReader(actual)
        for i,(s,x) in enumerate(zip(want,got,strict=True)):
            if int(s['ordinal'])!=i or any(x[k]!=v for k,v in s.items()):raise ValueError('scheduled operation mismatch')
            off=int(x['offset_ns']);intend=int(x['intended_ns']);r=int(x['release_ns']);w=int(x['write_ns']);c=int(x['completion_ns'])
            if intend!=group['origin_ns']+off:raise ValueError('origin mismatch')
            ok=x['status']=='ok'
            if ok and not 0<intend<=r<=w<=c:raise ValueError('unordered timestamps')
            if w:
                start=w if start is None else min(start,w);end=w if end is None else max(end,w)
            rows.append((off,int(x['position']),(c-intend)/1000 if ok else math.inf,(r-intend)/1000 if r>=intend else math.inf))
    phases,gap=read_clock(info['clock'])
    win=common_window([dict(port=g['port'],first_write_client_ns=start,last_write_client_ns=end)],phases,gap) if start and end else None
    work=analyze_compressor(folder/'work.csv',win) if info['role']=='shared' and win and win[1]>win[0] else None
    seconds=(win[1]-win[0])/1e9 if win and win[1]>win[0] else None
    return rows,dict(common_seconds=seconds,verified_bytes=work['verified_bytes'] if work else None,
                     verified_mib_s=work['verified_bytes']/2**20/seconds if work else None)

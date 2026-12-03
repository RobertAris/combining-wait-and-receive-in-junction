"""Recompute first-request and whole-burst admission from the verified arm and service tables."""
import argparse
import csv
from pathlib import Path
from collections import defaultdict
import json


def read(path):
    with path.open() as stream:return list(csv.DictReader(stream))


def analyze(burst,output):
    rows=[x for x in read(burst/'analysis/arm_metrics.csv') if x['block']!='pooled' and x['endpoint'] in ('all','first')]
    groups=defaultdict(dict)
    for r in rows:
        key=(r['stack'],r['gap_us'],r['block'],r['arm'])
        if r['endpoint'] in groups[key]:raise ValueError('duplicate primary arm')
        groups[key][r['endpoint']]=r
    if len(groups)!=120:raise ValueError('primary arm count')
    primary={}
    for (stack,gap,block,arm),r in groups.items():
        a=r['all'];f=r['first'];key=stack+'-'+gap
        d=primary.setdefault(key,dict(arms=0,first_pass=0,whole_fail=0,false_first=0,first_misses=0,
                                      all_misses=0,first_requests=0,requests=0,paced_false_first=0))
        d['arms']+=1;first=float(f['intended_p99_us'])<=200;whole=float(a['intended_p99_us'])<=200
        d['first_pass']+=first;d['whole_fail']+=not whole;d['false_first']+=first and not whole
        d['paced_false_first']+=first and not whole and float(f['fraction_first_attempt_lag_le_10us'])>=.99
        d['all_misses']+=int(a['slo_misses']);d['first_misses']+=int(f['slo_misses'])
        d['first_requests']+=int(f['scheduled']);d['requests']+=int(a['scheduled'])
    conditions={}
    for r in read(burst/'capacity-analysis-final/blocks.csv'):
        if r['role']!='shared':continue
        key=r['shape']+'-'+r['level'];v=conditions.setdefault(key,dict(blocks=0,first_plus_work=0,whole_plus_work=0,false_first_blocks=[]))
        auxiliary=(r['measurement_status']=='ok' and int(r['failed'])==0 and float(r['work_fraction'])>=.5 and
                   float(r['min_first_pacing'])>=.99 and float(r['min_achieved_pct'])>=98)
        first=auxiliary and float(r['first_p99_us'])<=200
        whole=first and float(r['all_p99_us'])<=200
        v['blocks']+=1;v['first_plus_work']+=first;v['whole_plus_work']+=whole
        if first and not whole:v['false_first_blocks'].append(int(r['block']))
    if sum(v['blocks'] for v in conditions.values())!=30:raise ValueError('shared controls')
    output.write_text(json.dumps(dict(primary=primary,shared=conditions),indent=2,sort_keys=True)+'\n')
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('burst',type=Path);p.add_argument('output',type=Path)
    a=p.parse_args();analyze(a.burst,a.output)

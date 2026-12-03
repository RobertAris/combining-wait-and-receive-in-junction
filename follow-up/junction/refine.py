"""Select the strongest tested stock foreground policy before changing BE queue delay."""
import argparse
import csv
import statistics
from collections import defaultdict
from comparisons import cells_for,freeze,run,treatment
from configs import OUT,stage
from worker_profiles import publish


def ranking(path):
    groups=defaultdict(list)
    with path.open() as stream:
        for row in csv.DictReader(stream):
            groups[row.get('treatment') or row['mode']].append(row)
    ranked=[]
    for label,rows in groups.items():
        by_block=defaultdict(list)
        for row in rows:by_block[row['block']].append(row)
        if len(by_block)!=3 or any(len(r)!=2 or {v['co'] for v in r}!={'True','False'} for r in by_block.values()):
            raise ValueError('unmatched calibration')
        co=[r for r in rows if r['co']=='True']
        qualifies=all(r['fixed_gate']=='True' for r in rows)
        mean=statistics.mean(float(r['common_work_fraction']) for r in co)
        latency=max(float(r['all_p99_us']) for r in co)
        ranked.append((not qualifies,-mean,latency,label))
    ranked.sort(key=lambda item:(*item[:3],item[3]!='fast10',item[3]))
    if not ranked or ranked[0][0]:raise ValueError('no qualifying stock config')
    return ranked


def main():
    p=argparse.ArgumentParser()
    p.add_argument('action',choices=['foreground','background','plan'])
    a=p.parse_args()
    low=ranking(OUT/'cal-a1.csv')[0][3];high=ranking(OUT/'cal-hi2.csv')[0][3]
    if low!='slow20' or high!='slow50':raise ValueError('prespecified refinement bracket does not hold')
    arms=[treatment(m) for m in ('fast10',low,high,'slow65','slow80','slow90')]
    path=freeze('ref1',cells_for(arms,[7,8,9],4000),'fast10','calibration')
    if a.action=='foreground':
        stage();publish();run(path)
    elif a.action=='background':
        best=ranking(OUT/'ref1-cells.csv')[0][3]
        arms=[treatment(best),treatment(best,1)]
        if best!='fast10':
            arms.append(treatment('fast10'))
        path=freeze('bed1',cells_for(arms,[7,8,9],4000),'fast10','calibration')
        run(path)
    else:
        print(path)

if __name__=='__main__':main()

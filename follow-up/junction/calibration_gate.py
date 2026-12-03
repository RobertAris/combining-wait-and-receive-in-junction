"""Cross-check the four observed pacing fractions before admitting a stock finalist."""
import argparse
import csv
from pathlib import Path
from configs import raw, MODES
from study import expected, verified_guest
from pacing import first_writes


def rates(path):
    with path.open() as stream:rows=list(csv.DictReader(stream))
    pairs={}
    for row in rows:
        key=(row['block'],row.get('treatment',row['mode']),row['rate'])
        arm=pairs.setdefault(key,{})
        co=row['co']=='True'
        if co in arm:raise ValueError('duplicate stock arm')
        arm[co]=row
    out=[]
    for (block,label,rate),arms in pairs.items():
        c,a=arms[True],arms[False]
        g=verified_guest(c['case'],expected(MODES[c['mode']][0]))
        measures=first_writes(raw/'capacity'/c['case'],raw/'capacity'/a['case'],g)
        for item,m in zip((c,a),measures,strict=True):
            if abs(float(item['pacing'])-m['full_release'])>1e-9 or abs(float(item['subset_pacing'])-m['overlap_release'])>1e-9:
                raise ValueError('pre-send pacing differs from stock analysis')
            out.append(dict(case=item['case'],label=label,block=block,co=item['co'],rate=rate,
                            qualifies=item['fixed_gate']=='True' and min(m['full_write'],m['overlap_write'])>=.99,**m))
    return out


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('source',type=Path);p.add_argument('output',type=Path);a=p.parse_args()
    out=rates(a.source)
    with a.output.open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(out[0]));w.writeheader();w.writerows(out)

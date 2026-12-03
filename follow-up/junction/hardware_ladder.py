"""Compare exposed hardware timing with the fastest qualifying software settings."""
from calibration_gate import rates
from comparisons import cells_for,freeze,run,treatment
from configs import OUT
from refine import ranking

def main():
    rows=rates(OUT/'bed1-cells.csv')
    passing={r['label'] for r in rows if all(q['qualifies'] for q in rows if q['label']==r['label'])}
    best=next(v[-1] for v in ranking(OUT/'bed1-cells.csv') if v[-1] in passing)
    software=treatment(best.removesuffix('be1'),1 if best.endswith('be1') else 10)
    arms=[treatment('fast10')]
    if software not in arms:arms.append(software)
    arms.extend(treatment(mode) for mode in ('hw50','hw65','hw80','hw100'))
    run(freeze('hwl1',cells_for(arms,[7,8,9],4000),'fast10','calibration'))
if __name__=='__main__':main()

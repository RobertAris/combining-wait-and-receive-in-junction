"""Generate the paired placement slides and manuscript table from closed physical runs."""
import argparse
import csv
import json
from pathlib import Path
from statistics import mean, stdev

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[1]
DATA=ROOT/'artifacts/extension-2026-12-02/burst/junction-focus'
SLIDES=ROOT/'report/dec03'

def summarize():
    decision=json.loads((DATA/'shareh1-verdict.json').read_text())
    if decision['unavailable'] or len(decision.get('measurements',[]))!=20:
        raise ValueError('ten complete paired measurements required')
    inference=decision['inference']
    arms={}
    for role in ('baseline','candidate'):
        rows=[r for r in decision['measurements'] if r['role']==role]
        if len(rows)!=10 or {r['block'] for r in rows}!=set(range(1,11)):raise ValueError('incomplete block set')
        arms[role]={}
        for field in ('work_mib_s','whole_us','subset_whole_us','achieved','common_ref_mib_s'):
            v=[r[field] for r in rows]
            arms[role][field]=dict(mean=mean(v),sd=stdev(v),low=min(v),high=max(v))
        arms[role]['failed']=sum(r['failed'] for r in rows)
        arms[role]['qualified']=sum(r['verified'] for r in rows)
    counts={}
    with (DATA/'shareh1-cells.csv').open() as stream:
        rows=list(csv.DictReader(stream))
    for label in ('hw50be1','sharedbe1'):
        co=[r for r in rows if r['treatment']==label and r['co']=='True']
        counts[label]=sum(int(r['scheduled']) for r in co)
    if len(set(counts.values()))!=1:raise ValueError('unequal colocated request counts')
    return arms,inference,counts

def main():
    a,v,c=summarize();base=a['baseline'];candidate=a['candidate']
    def span(d):return f"{d['low']:.1f}--{d['high']:.1f}"
    def avg(d):return f"{d['mean']:.1f} $\\pm$ {d['sd']:.1f}"
    b=base['work_mib_s'];s=candidate['work_mib_s'];n=v['both_qualifying_pairs']
    delta=100*v['mean_delta'];lo=100*v['lower95'];hi=100*v['upper95']
    if v['positive']: title='The guest compressor clears the ten-point target'
    elif n<10:title='Guest work increased, but the deployment gate failed' if delta>0 else 'The placement missed the deployment target'
    else:title='The comparison did not clear the ten-point target'
    slides=r"""\begin{frame}{TITLE}
\begin{center}\includegraphics[width=.88\linewidth,height=.49\textheight,keepaspectratio]{junction-held.pdf}\end{center}
Across ten paired blocks, moving control added \textbf{DELTA percentage points} of stock dedicated compressor throughput (paired bootstrap 95\% interval LO to HI). PASS/10 pairs met all service gates.
\evidence{Every block used a new seeded schedule and the same three physical cores. Diagnostics were disabled. Dashed line marks the 200\,$\mu$s all-position GET p99 target.}
\end{frame}
\begin{frame}{What the three server cores delivered}
\begin{tabularx}{\linewidth}{@{}Xrr@{}}\toprule
 & Stock IAS & Shared control\\\midrule
Verified compression, MiB/s & BM & CM\\
GET p99, full schedule ($\mu$s) & BS & CS\\
GET p99 during confirmed work ($\mu$s) & BO & CO\\
Minimum achieved GETs/s & BR & CR\\
Errors or timeouts & BF & CF\\\bottomrule
\end{tabularx}\par\vspace{3mm}
A separate diagnostic located Memcached and the compressor on different CPUs in 8 of 8 paired samples after the change. Stock placed both on CPU 4 in all 8 samples. The poller still consumed one CPU.
\evidence{Compression reports mean $\pm$ SD over ten colocated runs per arm. Latencies are the range of per-run p99s. NUM scheduled GETs per arm. Diagnostic thread snapshots were taken up to 27\,ms apart.}
\end{frame}
"""
    values=dict(TITLE=title,DELTA=f'{delta:+.1f}',LO=f'{lo:+.1f}',HI=f'{hi:+.1f}',PASS=str(n),BM=avg(b),CM=avg(s),
                BS=span(base['whole_us']),CS=span(candidate['whole_us']),BO=span(base['subset_whole_us']),CO=span(candidate['subset_whole_us']),
                BR=f"{base['achieved']['low']:,.0f}",CR=f"{candidate['achieved']['low']:,.0f}",BF=str(base['failed']),CF=str(candidate['failed']),NUM=f"{c['hw50be1']:,}")
    import re
    slides=re.sub(r'\b(?:'+'|'.join(values)+r')\b',lambda m:values[m[0]],slides)
    (SLIDES/'placement-result-slides.tex').write_text(slides)
    text=r"""The held comparison froze the stock finalist and the shared-control configuration before ten new schedule seeds. Each block ran both cache placements, each with the cache alone and with the compressor. Five blocks began with stock and five began with the candidate. A separate dedicated stock guest in each block supplied the common throughput denominator. We used a paired percentile bootstrap over blocks and included every block in the estimate.
\begin{center}\footnotesize\setlength{\tabcolsep}{3pt}\begin{tabular}{@{}lrr@{}}\toprule
 & Stock IAS & Shared control\\\midrule
Verified MiB/s, mean $\pm$ SD & BM & CM\\
All-position p99 range (\us) & BS & CS\\
Worker-overlap p99 range (\us) & BO & CO\\
Minimum GET/s & BR & CR\\\bottomrule
\end{tabular}\end{center}
Moving the auxiliaries to the polling CPU changed useful work by DELTA percentage points of a dedicated stock guest (95\% interval LO to HI). PASS of ten pairs passed every service gate in both configurations. Each arm scheduled NUM colocated requests. The full and overlap latency columns show the minimum and maximum per-run p99. The trial also included a matched service-only arm for every colocated run. A separate diagnostic observed the two applications on separate cores in eight of eight paired samples after the change. The stock diagnostic observed both on CPU 4 in eight of eight. The poller occupied approximately one core in both configurations.
"""
    text=re.sub(r'\b(?:'+'|'.join(values)+r')\b',lambda m:values[m[0]],text)
    (HERE/'placement-held.tex').write_text(text)
    print(json.dumps(dict(arms=a,inference=v,scheduled_per_arm=c),indent=2))

if __name__=='__main__':main()

"""Regenerate the direct comparison with the unmodified host-worker alternative."""
import csv
import json
from pathlib import Path
from statistics import mean,stdev
from figures import plt,PAPER,BLUE,GREEN,ORANGE,GREY,publish
from placement_text import DATA,HERE,SLIDES

def main():
    folder=DATA/'operator-paired'
    with (folder/'cases.csv').open() as f:rows=list(csv.DictReader(f))
    v=json.loads((folder/'decision.json').read_text())
    if len(rows)!=20 or not v['all_qualify'] or any(r['qualifies']!='True' for r in rows):raise ValueError('unqualified operator cases')
    arms={k:sorted([r for r in rows if r['role']==k and r['co']=='True'],key=lambda r:int(r['block'])) for k in ('host','guest')}
    if any([int(r['block']) for r in rr]!=[1,2,3,4,5] for rr in arms.values()):raise ValueError('incomplete paired series')
    plt.rcParams.update(PAPER)
    fig,(work,lat)=plt.subplots(1,2,figsize=(7.0,2.40))
    for b in range(5):
        y=5-b
        h=arms['host'][b];g=arms['guest'][b]
        for ax,field in [(work,'mib_s'),(lat,'overlap_us')]:
            x=[float(g[field]),float(h[field])]
            ax.plot(x,[y,y],color='#a5afb3',lw=1)
            for xx,m,col,name in zip(x,['s','o'],[GREEN,ORANGE],['Shared-control guest','Stock host worker'],strict=True):
                ax.plot(xx,y,m,color=col,ms=5,label=name if b==0 else None)
    work.set(xlabel='Verified compressor input (MiB/s)',ylabel='Paired block',xlim=(190,220))
    lat.set(xlabel='All-position overlap p99 (µs)',xlim=(119,205));lat.axvline(200,color=GREY,lw=1,ls='--')
    for ax in [work,lat]:
        ax.set_yticks(range(1,6),[5,4,3,2,1]);ax.grid(axis='x',alpha=.25)
    fig.legend(*work.get_legend_handles_labels(),loc='upper center',ncol=2,fontsize=8,frameon=False)
    fig.tight_layout(rect=(0,0,1,.9));publish(fig,HERE/'figures','operator-paired')
    h,g=([float(r['mib_s']) for r in arms[k]] for k in ('host','guest'))
    gap=-v['mean_mib_s'];lo,hi=(-z for z in reversed(v['mib_s_interval']))
    val=f'{gap:.1f} MiB/s';ci=f'{lo:.1f}--{hi:.1f}'
    (SLIDES/'operator-pair-slide.tex').write_text(r'''\begin{frame}{For a host-compatible worker, stock wins every pair}
\begin{center}\includegraphics[width=.89\linewidth,height=.47\textheight,keepaspectratio]{operator-paired.pdf}\end{center}
At idle priority on the stock control CPU, the host compressor delivered \textbf{'''+val+r'''} more verified input per second (95\% paired interval '''+ci+r''' MiB/s). Every cache-only and colocated run passed.
\evidence{Five fresh paired blocks on one host pair. Host and guest ran the same worker executable and zlib. Execution context and physical application placement both changed.}
\end{frame}
''')
    (HERE/'operator-held.tex').write_text(r'''\subsection*{The unmodified operator alternative}
An operator whose second job can run on the host can leave IAS unchanged and pin the compressor at idle priority on CPU 2 alongside stock control. We compared this deployment directly with shared-control guest compression on five fresh paired schedules, alternating order. All twenty cache trials across ten service launches met the full and overlap gates. Host work averaged '''+f'{mean(h):.1f} $\\pm$ {stdev(h):.1f}'+r''' MiB/s. Guest work averaged '''+f'{mean(g):.1f} $\\pm$ {stdev(g):.1f}'+r''' MiB/s (mean and sample SD). The host led in all five pairs by a mean of '''+val+r''' (paired bootstrap 95\% interval '''+ci+r''', exact two-sided sign test $p=0.0625$). This is a deployment comparison. Runtime environment and application core assignment both vary, so the difference cannot identify the intrinsic cost of a guest.
''')
if __name__=='__main__':main()

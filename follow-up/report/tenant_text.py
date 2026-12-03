"""Turn the sealed six-tenant sensitivity verdict into a figure and presentation section."""
import hashlib
import json
from pathlib import Path
from statistics import mean, median

from figures import plt, PAPER, publish, BLUE, GREEN, GREY
from placement_text import HERE, SLIDES

ROOT = HERE.parents[1]
BASEDIR = ROOT/'artifacts/extension-2026-12-02/burst/junction-focus/tenant-churn'
PLAN = '2c7b8d90b2e98f6d0f60cd1ba962fb12c5ab65f69faa9af4f5e1015f11d860e2'


def read(p):
    return json.loads(p.read_bytes())


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main():
    p = BASEDIR/'jf-cha-held2'
    decision = read(p/'held-portable.json')
    if (decision.get('plan_sha256') != PLAN or decision['manifest_sha256'] != digest(p/'held-manifest.json')
        or decision.get('integrity_errors') or len(decision['cells'])!=35):
        raise ValueError('an intact closed 35-cell study is required')
    evidence = read(BASEDIR/'independent/held-2-verdict.json')
    if {k:v for k,v in decision.items() if k!='reducer_sha256'} != {k:v for k,v in evidence.items() if k!='reducer_sha256'}:
        raise ValueError('independent raw verdict disagrees')
    rows = decision['cells']
    usable = {r['row']['block'] for r in rows if all(c.get('operational_gate') for c in rows if c['row']['block']==r['row']['block'])}
    if usable != {1,2,3} or decision['manifest_sha256'] != 'd26dde2ec927933818322c90b706bc74f20853527f2ff9aee4c94538e94a00b0':
        raise ValueError('unexpected held generation or complete-block set')
    if len({r['row']['case'] for r in rows}) != 35:
        raise ValueError('duplicate trial')
    def cells(mode,role):
        return [r for r in rows if r['row']['mode']==mode and r['row']['role']==role]
    den = {r['row']['block']:r['worker']['mib_per_s'] for r in rows if r['row']['role']=='dedicated' and r.get('operational_gate')}
    plt.rcParams.update(PAPER)
    fig,(lat,work)=plt.subplots(1,2,figsize=(7.8,2.7))
    summarized={}
    points = []
    for mode,legend,color,offset in [('hw50','Stock',BLUE,-.055),('shared','Shared control',GREEN,.055)]:
        for n,condition in enumerate(('quiet','pulse')):
            group=cells(mode,condition)
            ops=[r for r in group if r.get('operational_gate') and r['row']['block'] in usable]
            for r in ops:
                if r['protected']['co_run']['all_p99_us'] is None:
                    continue
                x=n+offset+.013*(r['row']['block']-3)
                marker='o' if r.get('gate') else 'X'
                lat.scatter(x,r['protected']['co_run']['all_p99_us']/1000,color=color,s=27,marker=marker)
                work.scatter(x,100*r['worker']['mib_per_s']/den[r['row']['block']],color=color,s=27,marker=marker)
                points.append(dict(case=r['row']['case'],block=r['row']['block'],condition=condition,mode=mode,
                                   qualified=r.get('gate',False),whole_p99_us=r['protected']['co_run']['all_p99_us'],
                                   mib_s=r['worker']['mib_per_s'],dedicated_mib_s=den[r['row']['block']]))
            summarized[(mode,condition)]=dict(qualified=sum(bool(r.get('gate')) for r in ops),operational=len(ops),
               full=[r['cache']['metrics']['all_p99_us'] for r in ops],
               protected=[r['protected']['co_run']['all_p99_us'] for r in ops],
               work=[r['worker']['mib_per_s'] for r in ops],
               slot=[s['response_ms'] for r in ops for s in r.get('pulse',{}).get('events',[])])
    for ax in (lat,work):
        ax.set(xticks=[0,1],xticklabels=['Quiet','Six tenant starts'],xlim=(-.3,1.3))
        ax.grid(axis='y',alpha=.18)
    lat.set(yscale='log',ylabel='GET p99 during guest work (ms)')
    lat.axhline(.2,ls='--',color=GREY,lw=1)
    work.set(ylabel='Work / dedicated guest (%)')
    from matplotlib.lines import Line2D
    fig.legend(handles=[Line2D([],[],marker='o',color=c,ls='',label=l) for c,l in ((BLUE,'Stock'),(GREEN,'Shared control'))]+
               [Line2D([],[],marker='X',color=GREY,ls='',label='Service gate missed')],loc='upper center',ncol=3,
               frameon=False,fontsize=8)
    fig.tight_layout(rect=(0,0,1,.88))
    publish(fig,HERE/'figures','tenant-joins')
    (HERE/'figures/tenant-joins.json').write_text(json.dumps(points,indent=2,sort_keys=True)+'\n')
    stock,shared=[summarized[(m,'pulse')] for m in ('hw50','shared')]
    def span(vals,scale=1):
        vals=[v/scale for v in vals if v is not None]
        return ('%.2f--%.2f'%(min(vals),max(vals))) if vals else 'unavailable'
    result = rf"Among three complete blocks, stock passed in {stock['qualified']}/3 and shared control in {shared['qualified']}/3. During verified compression, all-GET p99 was {span(stock['protected'],1000)} ms on stock and {min(shared['protected']):.0f} to {max(shared['protected']):.0f}\,$\mu$s with shared control."
    hypothesis = ('The stressed comparison cleared its prespecified throughput and service criteria.' if decision.get('deployment_claim')
                  else 'The stressed comparison did not clear the prespecified joint throughput and service criteria.')
    slide = r"""\begin{frame}{What happens when other tenants start?}
\begin{center}\includegraphics[width=.94\linewidth,height=.50\textheight,keepaspectratio]{tenant-joins.pdf}\end{center}
RESULT
\evidence{Three of five planned blocks completed. Both start new tenants on CPU 4. Crosses mark service failures. The dashed line marks the 200\,$\mu$s target.}
\end{frame}
""".replace('RESULT',result)
    text = r"""\subsection{Six new tenants during concurrent work}
The preceding placement comparisons had quiet control traffic. To test sensitivity to tenant arrivals, six separate processes each registered a best-effort tenant, ran the same Memcached binary with its version option, and exited. We issued one launch per second during the verified compressor interval. Both deployments began runtime initialization on CPU 4. CPU 0 ran the supervising script and the short affinity-setting helper. A post-window launch checked address reuse. We bound enrollment to six clean exits and exact version replies within 750 ms of intended launch, archived process identities, and checked every slot against both service and verified-worker clocks. One admission pilot exposed a race between disappearance of a terminating process's executable link and notification of its exit; we retained it, corrected the observer, and admitted using a separate successful acquisition. The five held seeds remained unopened during this repair.

RESULT HYPOTHESIS Acquisition stopped in the fourth block when one of 148 worker samples recorded last CPU 4 and affinity 2. Both CPUs belonged to the patched guest pool, but the frozen placement check required equality. The fifth block did not run. The three observed throughput differences were 15.66, 11.71 and 15.54 percentage points of dedicated throughput. A five-pair interval is unavailable. Median tenant startup in each block took 119--122 ms longer with shared control. Across the two arms, the response time of successfully verified version-only starts was STOCKTIME ms and SHAREDTIME ms, respectively, from intended launch to observed exit. This measures end-to-end tenant startup, including runtime initialization and registration. It does not isolate a Caladan control message. Transient frequency and startup cost could differ in a deployed service. The workload deliberately charges startup to the three service CPUs.
\fig{tenant-joins}{Held cache p99 and verified compressor output at the same 4,000 GET/s. Each point is one operationally validated block. A cross marks a failed service contract.}{fig:joins}
""".replace('RESULT',result).replace('HYPOTHESIS',hypothesis).replace('STOCKTIME',span(stock['slot'])).replace('SHAREDTIME',span(shared['slot']))
    (HERE/'tenant-held.tex').write_text(text)
    (SLIDES/'tenant-result-slide.tex').write_text(slide)


if __name__ == '__main__':
    main()

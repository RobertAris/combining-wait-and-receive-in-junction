"""Build the stock startup-affinity comparison from two frozen-plan raw replays."""
import hashlib
import json
from statistics import median
from pathlib import Path
from placement_text import HERE, SLIDES
from figures import BLUE, GREEN, ORANGE, GREY, PAPER, plt, publish

ROOT=HERE.parents[1]
RAW=ROOT/'artifacts/extension-2026-12-02/burst/junction-focus/bootstrap-alternative'
ARMS={'stock4':'Stock, start on CPU 4','stock2':'Stock, start on CPU 2','shared4':'Patch, start on CPU 4'}


def pinned(path, expected):
    data=path.read_bytes()
    if hashlib.sha256(data).hexdigest()!=expected:
        raise ValueError('unexpected artifact hash '+str(path))
    return json.loads(data)


def interval(xs, digits=0):
    if not xs:
        return 'unavailable'
    a,b=min(xs),max(xs)
    return f'{a:,.{digits}f}' if a==b else f'{a:,.{digits}f}--{b:,.{digits}f}'


def collect(spec):
    folder=RAW/spec['stamp']
    primary=pinned(folder/spec['primary'],spec['primary_sha256'])
    second=pinned(folder/spec['second'],spec['second_sha256'])
    stage=primary['stage']
    plan=pinned(folder/(stage+'-plan.json'),spec['plan_sha256'])
    manifest=pinned(folder/(stage+'-manifest.json'),spec['manifest_sha256'])
    key=('row','gate','operational_gate')
    if (primary['integrity_errors'] or second['integrity_errors']
            or primary['manifest_sha256']!=second['manifest_sha256'] or primary['manifest_sha256']!=spec['manifest_sha256']
            or primary['plan_sha256']!=second['plan_sha256'] or primary['plan_sha256']!=spec['plan_sha256']
            or [c['row'] for c in primary['cells']]!=plan['rows']
            or [tuple(c.get(k,False) for k in key) for c in primary['cells']]
              != [tuple(c.get(k,False) for k in key) for c in second['cells']]
            or primary.get('deployment_claim')!=second.get('deployment_claim')):
        raise ValueError('independent adjudication differs')
    if stage=='held':
        comp=primary['effect']['practical']
        pairs=second['effect']['pairs']
        if (comp['qualifying_blocks']!=pairs['count']
                or comp.get('paired_pct95')!=pairs['confirmed_paired_percentile95']):
            raise ValueError('independent paired estimate differs')
        for a,b in zip(primary['effect']['blocks'],second['effect']['blocks'],strict=True):
            if a['block']!=b['block'] or a['dedicated_mib_per_s']!=b['reference_mib_s']:
                raise ValueError('dedicated compressor denominator differs')
    rows=[]
    for a,b in zip(primary['cells'],second['cells'],strict=True):
        row=a['row']
        if row['role']!='pulse' or a.get('operational_gate') is not True:
            continue
        vals=[]
        for c in (a,b):
            vals.append((c['cache']['metrics']['all_p99_us'],c['protected']['co_run']['all_p99_us'],
                         c['worker']['mib_per_s'],c['protected']['co_run']['intended_throughput'],
                         [e['response_ms'] for e in c['pulse']['events']]))
        if vals[0]!=vals[1]:
            raise ValueError('raw p99, completed work or registration times disagree: '+row['case'])
        full,protected,work,rate,times=vals[0]
        rows.append(dict(arm=row['arm'],block=row['block'],case=row['case'],qualified=a['gate'],
                         full_us=full,protected_us=protected,worker_mib_s=work,achieved_get_s=rate,tenant_ms=times))
    return primary,manifest,rows


def main():
    spec=json.loads((SLIDES/'bootstrap-study.json').read_bytes())
    primary,manifest,rows=collect(spec)
    stage=primary['stage']
    plt.rcParams.update(PAPER)
    fig,(lat,work)=plt.subplots(1,2,figsize=(8.2,2.6),layout='constrained')
    labels=['Stock\nstart on 4','Stock\nstart on 2','Patch\nstart on 4']
    for pos,(arm,color) in enumerate(zip(ARMS,(ORANGE,BLUE,GREEN),strict=True)):
        observations=[r for r in rows if r['arm']==arm]
        for i,r in enumerate(observations):
            x=pos+.043*(i-(len(observations)-1)/2)
            for ax,key in ((lat,'protected_us'),(work,'worker_mib_s')):
                ax.scatter(x,r[key],marker='o' if r['qualified'] else 'x',s=33,
                           color=color,linewidths=1.2,zorder=3)
    lat.set(yscale='log',ylabel='Whole-burst p99 (µs)')
    lat.axhline(200,ls='--',color=GREY,lw=1)
    lat.set_yticks([100,200,1000,10000,50000],labels=['100','200','1,000','10,000','50,000'])
    work.set_ylabel('Verified compressor work (MiB/s)')
    for ax in (lat,work):
        ax.set_xticks(range(3),labels=labels)
        ax.set_xlim(-.48,2.48)
        ax.grid(axis='y',alpha=.17)
    publish(fig,HERE/'figures','bootstrap-affinity')
    table=[]
    for arm,label in ARMS.items():
        runs=[r for r in rows if r['arm']==arm]
        table.append(f"{label} & {sum(r['qualified'] for r in runs)}/{len(runs)} & "
                     f"{interval([r['protected_us'] for r in runs])} & "
                     f"{interval([r['worker_mib_s'] for r in runs],1)}" + r"\\")
    if stage=='held':
        comp=primary['effect']['practical']
        n=comp['qualifying_blocks']
        if comp['all_qualify']:
            delta=100*comp['mean_normalized_delta']
            lo,hi=[100*x for x in comp['paired_pct95']]
            verdict=(f'The patch added {delta:.1f} dedicated-compressor points over stock CPU 2 '
                     f'(paired 95\\% interval {lo:.1f}--{hi:.1f}).')
            verdict+=(' The ten-point deployment criterion passed.' if primary['deployment_claim'] else
                      ' The prespecified deployment criterion failed.')
        else:
            verdict=f'{n} of five planned stock CPU 2 versus patch pairs met every admission criterion. The five-pair deployment threshold remains unverified.'
    else:
        verdict='These are operational pilot measurements. The five-pair held comparison remains open.'
    if not manifest['complete']:
        verdict+=f" Acquisition stopped after {len(manifest['outcomes'])} of {len(primary['cells'])} planned cells."
    slide_verdict=verdict
    details=''
    if stage=='held' and spec['manifest_sha256']=='4f7be38a475124c3ad02bf1726563d65eba61c7f3ea6f9148ff00ee58de75ffb':
        slow=[r['protected_us']/1000 for r in rows if r['arm']=='stock4']
        fast=[r['protected_us'] for r in rows if r['arm']=='stock2']
        slide_verdict=(f"Moving stock startup cut whole-burst p99 from {interval(slow,1)} ms to "
                      f"{interval(fast)}"+r"\,$\mu$s. Stock passed 3/4 runs. One first-GET p99 reached 218\,$\mu$s. "
                      "Two of five planned patch comparisons qualified.")
        details=(r" In block three, stock CPU 2 had an all-position p99 of 177.8\,$\mu$s during compression, "
                 r"while its first-position p99 reached 217.5\,$\mu$s. All observed pulse arms delivered 4,000 GETs/s. "
                 "Across the three fully observed blocks, the patch added 6.85, 10.78 and 10.59 dedicated-compressor points. "
                 "These are descriptive effects. The fourth block stopped when the compressor verifier lost its process identity during teardown; the final sentinel never ran.")
    body='\n'.join(table)
    startup=[]
    for arm,label in ARMS.items():
        medians=[median(r['tenant_ms']) for r in rows if r['arm']==arm]
        if medians:
            startup.append(f"{label.lower()} {interval(medians,1)} ms")
    slide=r"""\begin{frame}{Can stock protect the cache by moving tenant startup?}
\centering\includegraphics[width=.89\linewidth,height=.49\textheight,keepaspectratio]{bootstrap-affinity.pdf}\par\smallskip\raggedright
VERDICT
\evidence{Each point is one verified run with six version-only launches at 4,000 GETs/s. Crosses missed admission. The dashed line is the 200\,$\mu$s target. Stock guests run on CPU 4 after registration.}
\end{frame}
""".replace('VERDICT',slide_verdict)
    section=r"""\subsection{Changing only the startup affinity on stock}
The transient runtime normally starts on CPU 4, where the stock cache and guest execute. We evaluated a stock operator intervention that applies \texttt{taskset -c 2} during initialization. After registration IAS still schedules that guest only on CPU 4. We checked the startup log CPU, process identity, affinity, and post-registration marker. The cache, compressor, polling and control CPUs were unchanged between the two stock arms. The patched arm launched its transient on CPU 4. Stock CPU 2 and patched CPU 4 were assigned five prospective paired blocks; the stock CPU 4 control was included in the first three. Each arm had its own cache-alone reference. Latency below covers all GET positions during verified compression. The table counts independently verified pulse runs, including service failures.
\begin{center}\footnotesize\setlength{\tabcolsep}{3pt}\begin{tabular}{@{}lrrr@{}}\toprule
Placement & Passes/runs & p99 ($\mu$s) & MiB/s\\\midrule
TABLE
\bottomrule\end{tabular}\end{center}
VERDICT
Across runs, median time from intended tenant launch to exit was STARTUP. This includes initial runtime work and IAS registration.
""".replace('TABLE',body).replace('VERDICT',verdict+details).replace('STARTUP',', '.join(startup))
    (SLIDES/'bootstrap-result-slide.tex').write_text(slide)
    (HERE/'bootstrap-held.tex').write_text(section)
    (HERE/'figures/bootstrap-display.json').write_text(json.dumps(dict(stage=stage,rows=rows,verdict=verdict),sort_keys=True,indent=2)+'\n')


if __name__=='__main__':
    main()

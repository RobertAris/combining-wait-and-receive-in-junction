"""Render the versioned echo capacity sweeps from their offline trial replays."""
import csv
import hashlib
import json
from pathlib import Path
from statistics import median
from figures import plt, PAPER, publish
from placement_text import HERE, SLIDES

ROOT=HERE.parents[1]
ECHO=ROOT/'artifacts/extension-2026-12-02/echo-max-private'
MANIFEST=SLIDES/'echo-studies.json'
ARMS=('direct','native')


def read_pinned(path, sha):
    data=path.read_bytes()
    if hashlib.sha256(data).hexdigest()!=sha:
        raise ValueError('decision hash differs: '+str(path))
    return json.loads(data)


def span(values):
    return None if not values else dict(min=min(values),median=median(values),max=max(values))


def sender_section():
    pin=SLIDES/'echo-prefault.json'
    if not pin.exists():
        return ''
    digest=json.loads(pin.read_bytes())['sha256']
    study=read_pinned(ECHO/'prefault-4096-16mib/replay'/digest/'summary.json',digest)
    controls=study['trials'][:6]
    if len(controls)!=6 or any(r['mode']!='linux' or r['rate']!=520000 for r in controls):
        raise ValueError('unexpected first-touch control grid')
    timing={}
    for arm in ('A','B'):
        runs=[r for r in controls if r['id'].endswith('-'+arm) and r.get('raw_evidence_verified') is True]
        shards=[s for r in runs for s in r['phase_counts']['measure']]
        if len(runs)!=3 or sum(s['released'] for s in shards)!=7_800_000:
            raise ValueError('expected three fully released Linux controls per arm')
        timing[arm]=[sum(s[k]['over_250us'] for s in shards) for k in ('first_half_second','last_four_and_half_seconds')]
    a,b=timing['A'],timing['B']
    lines=[r'\paragraph{Sender controls.} At 520,000 four-KiB echoes/s, Linux passed 0/3 reserve trials with lazy allocation and 3/3 after the sender pre-touched its buffers. '
           f'Across 7.8 million releases per arm, counts over 250'+r'\,$\mu$s late fell from '
           f'{a[0]:,} to {b[0]:,} in the first half-second and from {a[1]:,} to {b[1]:,} thereafter.']
    reserve=study['trials'][6:9]
    if study['decision']['controls']!='go' or [r['status'] for r in reserve]!=['sustained','client_pacing','sustained']:
        raise ValueError('unexpected reserve gate')
    lines.append('Only two of three fresh 500,000/s controls qualified. All twelve dependent Junction cases stayed unstarted.')
    million=SLIDES/'echo-million64.json'
    if million.is_file():
        entry=json.loads(million.read_bytes())
        probe=read_pinned(ECHO/'million-64-16mib/replay'/entry['sha256']/'summary.json',entry['sha256'])
        stage_dir=ECHO/'million-64-16mib'
        if ([r['status'] for r in probe['trials']]!=['client_pacing','client_pacing','sustained']+['unstarted']*6
                or hashlib.sha256((stage_dir/'client-stage.json').read_bytes()).hexdigest()!=probe['stage_sha256']
                or hashlib.sha256((stage_dir/'staged-plan.json').read_bytes()).hexdigest()!=entry['stage_sha256']):
            raise ValueError('unexpected million-rate case ledger')
        lines.append(r'In a separate 64-byte probe, one of three Linux controls sustained 1.25 million echoes/s with the required release fidelity. All six planned 1 million/s Junction runs stayed unstarted. The one qualifying reserve had 351 ms p99. The echo pacing rule scales with measured latency and has no absolute service-latency ceiling.')
    return '\n'+' '.join(lines)+'\n'


def sender_plot():
    pin=SLIDES/'echo-prefault-controls.json'
    if not pin.exists():
        return
    spec=json.loads(pin.read_bytes())
    final=json.loads((SLIDES/'echo-prefault.json').read_bytes())['sha256']
    decision=read_pinned(ECHO/'prefault-4096-16mib/replay'/final/'summary.json',final)
    other=read_pinned(ECHO.parent/'independent-checks/prefault-physical/controls-independent.json',
                      spec['independent_sha256'])
    if not other['six_control_captures_verified'] or other['controls_gate']!=decision['decision']['controls']:
        raise ValueError('Linux calibration evidence differs')
    fig,axes=plt.subplots(1,2,figsize=(7.2,2.7),layout='constrained')
    pairs={}
    for row,raw in zip(decision['trials'][:6],other['trial_rows'],strict=True):
        if row['id']!=raw['id'] or row['status']!=raw['replay']['status']:
            raise ValueError('Linux case identity or outcome differs')
        pair=pairs.setdefault(raw['block'],{})
        pair[raw['arm']]=[]
        for name,check in [('first_half_second','first_0p5s'),('last_four_and_half_seconds','remaining_4p5s')]:
            fields={k:sum(sh[name][k] for sh in row['phase_counts']['measure']) for k in ('over_250us','released','scheduled')}
            if any(v!=raw['raw']['measure'][check][k] for k,v in fields.items()) or fields['released']!=fields['scheduled']:
                raise ValueError('raw timing-bin count differs')
            pair[raw['arm']].append(fields['over_250us'])
    for i,(ax,title) in enumerate(zip(axes,['First 0.5 seconds','Remaining 4.5 seconds'],strict=True)):
        for block,values in pairs.items():
            ax.plot([0,1],[values[a][i] for a in ('A','B')],marker='o',ms=5,color='#187a70',alpha=.8)
        ax.set(xticks=[0,1],xticklabels=['Lazy allocation','Pre-touch'],xlim=(-.23,1.23),yscale='log',title=title)
        ax.grid(axis='y',alpha=.2)
    axes[0].set_ylabel('Releases over 250 µs late')
    publish(fig,HERE/'figures','echo-sender-first-touch')
    (SLIDES/'echo-sender-slide.tex').write_text(r"""\begin{frame}{Preparing sender buffers changed the capacity test}
\centering\includegraphics[width=.89\linewidth,height=.46\textheight,keepaspectratio]{echo-sender-first-touch.pdf}\par\smallskip\raggedright
At 520,000 four-KiB echoes/s, Linux passed 0/3 reserve runs with lazy allocation and 3/3 with pre-touch. A fresh 500,000/s reserve passed 2/3. The twelve dependent Junction cases stayed unstarted.
\evidence{Each line connects one A/B pair. Every run validated 2.6 million measured replies. Both arms used eight senders, the same one-second start lead, queue sizes and release schedule.}
\end{frame}
""")


def describe(entry):
    source=ECHO/entry['summary']
    raw=read_pinned(source,entry['sha256'])
    if 'modes' in raw:
        if not (raw['campaign_verified'] and raw['complete_schedule']):
            raise ValueError('incomplete campaign '+entry['id'])
        arms=raw['modes']
        path=source.parent/'cells.csv'
        if hashlib.sha256(path.read_bytes()).hexdigest()!=entry['csv_sha256']:
            raise ValueError('cell file differs')
        with path.open() as f:
            rows=list(csv.DictReader(f))
        def counts(r):
            return dict(rate=r['rate'],ok=r['sustained_repeats'],adverse=r['adverse_repeats'],reserve=r['clean_reference_repeats'])
        grids={m:[counts(r) for r in arms[m]['grid']] for m in ARMS}
        bounds={m:arms[m]['strict_interval']['upper'] for m in ARMS}
    else:
        if hashlib.sha256((source.parent/'summary.csv').read_bytes()).hexdigest()!=entry['csv_sha256']:
            raise ValueError('deep-queue trial CSV differs')
        rows=raw['trials']
        if any(r['status'] in ('unstarted','capture_pending') for r in rows):
            raise ValueError('incomplete deep-queue study')
        grids={m:[dict(rate=r['rate'],ok=r['sustainable'],adverse=r['adverse'],reserve=r['reserve_support'])
                  for r in raw['arms'][m]['rungs']] for m in ARMS}
        bounds={m:raw['arms'][m]['upper'] for m in ARMS}
    if len(rows)!=9*len(grids['direct']) or set(r['id'] for r in rows)!=set(entry['case_ids']):
        raise ValueError('missing or duplicate planned case')
    arms={}
    for mode in ARMS:
        grid=grids[mode]
        lower=max((r['rate'] for r in grid if r['ok']==3),default=None)
        clean=max((r['rate'] for r in grid if r['ok']==r['reserve']==3),default=None)
        qualified=[r for r in rows if r['mode']==mode and int(r['rate'])==clean and r['status']=='sustained']
        if clean and len(qualified)!=3:
            raise ValueError('replay and original endpoint counts differ')
        upper=bounds[mode]
        if upper and not any(r['rate']==upper and r['adverse']==r['reserve']==3 for r in grid):
            raise ValueError('strict upper without all required controls')
        arms[mode]=dict(repeated_lower=lower,headroom_confirmed_lower=clean,strict_upper=upper,grid=grid,
                        achieved_at_confirmed_lower=span([float(r['achieved']) for r in qualified]),
                        p99_us_at_confirmed_lower=span([float(r['p99_us']) for r in qualified]),
                        repeats=[r['id'] for r in qualified])
    return dict(id=entry['id'],size=entry['size'],queue_mib=entry['queue_mib'],arms=arms)


def plot(studies):
    from matplotlib.colors import ListedColormap, BoundaryNorm
    from matplotlib.patches import Patch
    import numpy as np
    plt.rcParams.update(PAPER)
    fig, axes=plt.subplots((len(studies)+1)//2,2,squeeze=False,figsize=(7.5,1.9*((len(studies)+1)//2)+.55))
    colors=['#f1f1f0','#c5dbd7','#7bb0a5','#187a70']
    for ax, s in zip(axes.flat,studies):
        g=s['arms'];rates=[r['rate'] for r in g['direct']['grid']]
        matrix=np.array([[r['ok'] for r in g[m]['grid']] for m in ARMS]+[[r['reserve'] for r in g['direct']['grid']]])
        ax.imshow(matrix,cmap=ListedColormap(colors),norm=BoundaryNorm([-.5,.5,1.5,2.5,3.5],4),aspect='auto')
        for i in range(3):
            for j in range(len(rates)):
                setup=s['id']=='fixed-64' and rates[j]>=760000
                txt='setup' if setup else str(matrix[i,j])+'/3'
                ax.text(j,i,txt,ha='center',va='center',color='white' if matrix[i,j]==3 else '#293b42',fontsize=9)
        size='64 bytes' if s['size']==64 else '4 KiB'
        ax.set_title(f"{size} · {s['queue_mib']} MiB sender queue",fontsize=10,weight='bold')
        ax.set_xticks(range(len(rates)),[str(r//1000) for r in rates])
        ax.set_yticks(range(3),['Direct epoll','Native','Linux ×1.25'])
        ax.tick_params(length=0,pad=4)
        ax.set(xlabel='Offered rate (thousand echoes/s)')
        for spine in ax.spines.values():spine.set_visible(False)
    for ax in list(axes.flat)[len(studies):]:ax.axis('off')
    fig.tight_layout(pad=1.2, h_pad=1.8)
    publish(fig,HERE/'figures','echo-capacity-rungs')


def pretty(rate):
    return 'open' if rate is None else f'{rate/1000:g}k'


def main():
    entries=json.loads(MANIFEST.read_bytes())
    studies=[describe(e) for e in entries]
    plot(studies)
    output=HERE/'figures/echo-display.json'
    output.write_text(json.dumps(studies,indent=2,sort_keys=True)+'\n')
    table=[]
    for s in studies:
        label='64 B' if s['size']==64 else '4 KiB'
        cells=[]
        for mode in ARMS:
            r=s['arms'][mode]
            lower=r['headroom_confirmed_lower']
            cells.append(('unresolved' if lower is None else pretty(lower))+' / '+pretty(r['strict_upper']))
        table.append(f"{label} & {s['queue_mib']} MiB & "+' & '.join(cells)+r'\\')
    body='\n'.join(table)
    slide=r"""\begin{frame}{Which echo rates could both the server and client sustain?}
\begin{tabular}{@{}llrr@{}}\toprule
Payload & Queue/connection & Direct epoll & Native \waitrecv\\\midrule
"""+body+r"""
\bottomrule\end{tabular}\par\vspace{4mm}
Each entry gives the demonstrated rate with client headroom and the strict upper bound, in echoes/s. A lower bound requires all three repeats to sustain load and all three Linux controls to sustain 125\% of it.
\evidence{Eight client cores, 256 registered sockets and 64 active. Every upper bound requires three complete, timely measured shortfalls and three passing Linux controls. An open endpoint leaves the maximum unknown.}
\end{frame}
"""
    high = next((study for study in studies if study['id']=='admitted64'), None)
    extra=''
    if high:
        a,b=[high['arms'][mode] for mode in ARMS]
        if a['headroom_confirmed_lower'] and a['headroom_confirmed_lower']==b['headroom_confirmed_lower']:
            ar,br=a['p99_us_at_confirmed_lower'],b['p99_us_at_confirmed_lower']
            extra=(f"At {pretty(a['headroom_confirmed_lower'])} offered 64-byte echoes/s, intended-arrival p99 "
                   f"was {ar['min']/1000:.2f}--{ar['max']/1000:.2f} ms for direct epoll and "
                   f"{br['min']/1000:.2f}--{br['max']/1000:.2f} ms for native.")
            slide=slide.replace('Each entry gives the demonstrated rate with client headroom and the strict upper bound, in echoes/s. A lower bound requires all three repeats to sustain load and all three Linux controls to sustain 125'+chr(92)+'% of it.',
                                'Each entry gives a demonstrated lower and a strict upper endpoint. '+extra)
    (SLIDES/'echo-result-slides.tex').write_text(slide)
    text=r"""\paragraph{Independent per-path capacity.}
We used an eight-core sharded generator on the 25-Gb/s link and independently qualified direct epoll and native receive on the same hardware and socket population. Each run warmed for two seconds and measured for five. The 125\% reserves used a separate Linux echo peer and the identical sender. We verified per-host packet and byte counter movement, link speed, counter errors and client clock timing. The candidate lower must sustain the offered rate in all three complete runs. A strict upper requires three complete, timely measured shortfalls at a higher rate and a verified 125\% reserve. We retained setup failures, finite-queue overflow and imprecisely timed requests as separate outcomes.
\begin{center}\footnotesize\setlength{\tabcolsep}{3pt}\begin{tabular}{@{}llrr@{}}\toprule
Payload & Queue & Direct low / high & Native low / high\\\midrule
"""+body+r"""
\bottomrule\end{tabular}\end{center}
Rates are echoes/s. Low endpoints also require all three 125\% reserve runs. An open high endpoint precludes a ratio of maximum throughputs. Above 560k/s the original fixed 64-byte grid encountered an input-count limit before sending traffic. The separate 16-MiB sender series has its own binary and headroom checks. We make comparisons within a queue policy.
"""
    if extra:
        text += '\n'+extra+r' The echo capacity contract enforces timely sender releases and sustained throughput. The 200\,$\mu$s objective applies to the separate bursty-cache study.'+'\n'
    (SLIDES/'echo-extension.tex').write_text(text+sender_section())

if __name__=='__main__':
    main()
    sender_plot()

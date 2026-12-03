"""Render the two-service-core deployment test from the closed, independently replayed pairs."""
import json
from hashlib import sha256
from figures import plt, PAPER, GREEN, BLUE, GREY, publish
from placement_text import DATA, HERE, SLIDES


def main():
    folder = DATA/'two-core/absolute-release'
    report = json.loads((folder/'replay-decision.json').read_bytes())
    audit = json.loads((folder/'independent/independent-summary.json').read_bytes())
    plan_sha = sha256((folder/'plan.json').read_bytes()).hexdigest()
    if not (report['complete_chronology'] and audit['chronology_valid'] and
            report['plan_sha256'] == audit['plan_sha256'] == plan_sha and
            report['qualifying_modes'] == audit['qualified'] == {'stockmask':False,'twocore':False}):
        raise ValueError('the independent release and primary decision must agree')
    blocks = audit['blocks']
    sequence = [(b,m) for b in range(1,6) for m in
                (('stockmask','twocore') if b%2 else ('twocore','stockmask'))]
    if [(b['block'],b['mode']) for b in blocks] != sequence:
        raise ValueError('unexpected pairing')
    full = [b['cache']['co']['full']['all_p99_us'] for b in blocks]
    host = [b['cache']['co']['host']['all_p99_us'] for b in blocks]
    if not (max(full)<=200<min(host) and all(b['host_retention']>=.95 and
            b['work']['guest']['mib_s']>=audit['absolute_guest_floor_mib_s'] for b in blocks)):
        raise ValueError('the release thresholds or the written interpretation need review')
    plt.rcParams.update(PAPER)
    fig, axes = plt.subplots(1,2,figsize=(7.1,2.35),sharey=True)
    for ax, mode, name in zip(axes, ('stockmask','twocore'), ('Stock cpuset','Explicit two-core patch')):
        subset = [b for b in blocks if b['mode']==mode]
        for b in subset:
            vals = [b['cache']['co'][win]['all_p99_us'] for win in ('full','host')]
            ax.plot([0,1], vals, color='#a7afb3',linewidth=1.1,zorder=1)
            ax.scatter([0,1], vals, color=[BLUE,GREEN],s=22,zorder=2)
        ax.axhline(200,color=GREY,ls='--',lw=1)
        ax.set(xlim=(-.3,1.3),xticks=[0,1],xticklabels=['Full schedule','Host worker live'],title=name)
        ax.grid(axis='y',alpha=.15)
    axes[0].set_ylabel('All-position GET p99 (µs)')
    fig.tight_layout()
    publish(fig,HERE/'figures','absolute-work-window')
    values = dict(full_lo=min(full),full_hi=max(full),host_lo=min(host),host_hi=max(host),
                  low_ret=100*min(b['host_retention'] for b in blocks),floor=audit['absolute_guest_floor_mib_s'])
    text = r"""\subsection{Releasing an entire service CPU}
Can an operator keep two jobs inside Junction and put an independent third job on the former control CPU? We constrained the cache, its in-Junction compressor and the I/O kernel to CPUs 3 and 4 from startup, then ran a second verified compressor under ordinary Linux scheduling on CPU 2. The unchanged scheduler declared CPUs 2, 3 and 4 inside the restricted cpuset; its fresh startup log confirmed that its attempt to place a control thread on CPU 2 failed. The second configuration explicitly accepted a two-CPU pool. Both arms used a physical budget of three cores, verified placement and unchanged application binaries.

Five new, counterbalanced pairs used separate seeds and a contemporaneous dedicated host-worker reference. We required both compressors to make progress simultaneously, the host to retain 95\% of its dedicated throughput, and the guest to sustain at least FLOOR MiB/s. The guest threshold was fixed from the maximum of three earlier stock calibration blocks. Every arm cleared both work thresholds. The host retained at least RET\%, and measured CPU counters established overlapping execution in each half of the common work interval.

All 1.92 million colocated and cache-alone replies validated. Across the ten colocated runs, all-position p99 was FULLLO--FULLHI\us\ over the full schedule. Across cache requests within the verified host-worker window it was HOSTLO--HOSTHI\us. Each deployment failed all five matched blocks on that protected window. Stock also missed the separate first-GET full-epoch gate once (223.0\us); all matched cache-alone cuts passed. On this server and workload, allocating CPU 2 to the additional service violated the two-CPU cache contract in both configurations. It leaves the mechanism of the transient increase in latency unresolved.
\fig{absolute-work-window}{Each segment connects two p99s from the same run. All five runs of each configuration cross the service target when evaluation is restricted to requests served during verified host work.}{fig:absolute}
"""
    slide = r"""\begin{frame}{Giving a third job a whole CPU breaks the cache contract}
\begin{center}\includegraphics[width=.90\linewidth,height=.48\textheight,keepaspectratio]{absolute-work-window.pdf}\end{center}
Both compressors cleared their work floors. Full-schedule all-GET p99 stayed below 200\,$\mu$s in ten colocated runs. During verified host compression, whole-burst p99 rose to \textbf{HOSTLO--HOSTHI\,$\mu$s}. The two-CPU service failed in all five pairs.
\evidence{Two service CPUs for the poller, cache and guest worker; one for a separate host compressor. Five new seeds. Stock also missed full-schedule first-GET p99 once (223\,$\mu$s). Each line follows one cache run.}
\end{frame}
"""
    subs = {'FULLLO':f"{values['full_lo']:.1f}",'FULLHI':f"{values['full_hi']:.1f}",
            'HOSTLO':f"{values['host_lo']:.1f}",'HOSTHI':f"{values['host_hi']:.1f}",
            'FLOOR':f"{values['floor']:.2f}",'RET':f"{int(values['low_ret']*100)/100:.2f}"}
    for key, value in subs.items():
        text=text.replace(key,value)
        slide=slide.replace(key,value)
    (HERE/'absolute-held.tex').write_text(text)
    (SLIDES/'absolute-result-slide.tex').write_text(slide)

if __name__ == '__main__':
    main()

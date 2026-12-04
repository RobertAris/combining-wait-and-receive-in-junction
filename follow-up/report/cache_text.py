"""Generate cache service findings for the original-project paper and both talks."""
import csv
import json
from pathlib import Path
from statistics import mean,stdev

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[1]; DATA=ROOT/'artifacts/extension-2026-12-02/memcached-waitrecv'
SLIDES=ROOT/'report/dec03'

def load(path):return json.loads(path.read_bytes())
def write(name,text):name.write_text(text.strip()+'\n')
def main():
    plan=load(DATA/'held-plan.json');verdict=load(DATA/'analysis/decision.json')
    rows=list(csv.DictReader((DATA/'analysis/curves.csv').open()))
    held=[r for r in rows if r['stage']=='held']
    rates=plan['loads'];seeds=plan['seeds']
    assert len(held)==2*len(rates)*len(seeds) and all(r['external_ok']=='True' and int(r['errors'])+int(r['timeouts'])==0 for r in held)
    cells=[]
    for rate in rates:
        arms=[]
        for mode in ('stock','native'):
            rr=sorted((r for r in held if int(r['rate'])==rate and r['mode']==mode),key=lambda r:int(r['seed']))
            if [int(r['seed']) for r in rr]!=seeds:raise ValueError('missing matched arm')
            arms.append(dict(p99=mean(float(r['p99_us']) for r in rr),sd=stdev(float(r['p99_us']) for r in rr),
                 cpu=mean(float(r['service_cores']) for r in rr),rps=mean(float(r['achieved']) for r in rr),
                 qualified=sum(r['qualifies']=='True' for r in rr)))
        cells.append((rate,*arms))
    diagnostics=[]
    for p in sorted((DATA/'runs').glob('usr-diagnostic-*/diagnostic.json')):
        v=load(p);h={int(k):n for k,n in v['positive_socket_hist'].items()};hp={int(k):n for k,n in v['complete_command_peer_hist'].items()}
        n=sum(h.values());multiple=sum(n for k,n in h.items() if k>1)
        if n!=v['waits'] or not n or sum(hp.values())!=n:raise ValueError('diagnostic histogram basis')
        rate=int(p.parent.name.split('-')[2][1:])
        diagnostics.append((rate,n,100*multiple/n,v['commands']/n,100*v['measured_coverage'],v['positive_waits_at_cap']))
    diagnostics.sort()
    d=diagnostics[-1]
    assert d[0]==200000 and len(cells)==3
    if verdict['positive']:raise ValueError('narrative requires a new result interpretation')
    t='\n'.join(f"{rate/1000:.1f}k & {s['p99']:.1f} $\\pm$ {s['sd']:.1f} & {a['p99']:.1f} $\\pm$ {a['sd']:.1f} & {s['cpu']:.3f} / {a['cpu']:.3f} & {s['qualified']}/5, {a['qualified']}/5 "+r'\\' for rate,s,a in cells)
    slide=r"""\begin{frame}{One wait can complete commands from several clients}
\begin{tabular}{@{}rrrrr@{}}\toprule
Offered ops/s & Positive waits & Multi-socket & Cmds/wait & Cmds covered\\\midrule
"""+'\n'.join(f"{rate:,} & {n:,} & {multi:.1f}\\% & {cmd:.2f} & {cov:.1f}\\% "+r'\\' for rate,n,multi,cmd,cov,cap in diagnostics)+r"""
\bottomrule\end{tabular}\par\vspace{3mm}
At 200k, 15,660 retained waits completed commands from at least two peers. A separate whole-epoch counter reported 38.63\% multi-socket waits.
\evidence{Four separate captures. At 200k the ring overwrote 2.34 million records. Full writes met the 20\,$\mu$s budget for 96.43\% of measured commands; the requirement was 99\%.}
\end{frame}
\begin{frame}{The client limits the high-rate cache comparison}
\begin{center}\includegraphics[width=.95\linewidth,height=.59\textheight,keepaspectratio]{cache-calibration-talk.pdf}\end{center}
\evidence{Each point is one calibration run. The dashed line marks the 99\% pacing requirement. Both pollers used approximately one core. Separate held pairs follow.}
\end{frame}
\begin{frame}{Batching did not establish more cache capacity}
\begin{tabular}{@{}lrrrr@{}}\toprule
Offered & Libevent p99 & Native p99 & Foreground cores & Gates passed\\
ops/s & $\mu$s & $\mu$s & stock / native & stock, native\\\midrule
"""+t+r"""
\bottomrule\end{tabular}\par\vspace{3mm}
Each row uses five fresh pairs. Both paths delivered the offered traffic with zero errors. The poller used one additional core. Client write timing limited the validated load range.
\evidence{Mean and sample SD across the five ordinary runs per arm. Gates require 99\% of full writes within 20\,$\mu$s. A 12-core client also missed this requirement at 200k.}
\end{frame}"""
    sender = load(DATA/'async-sender/decision.json')
    trials = sender['trials']
    if sender['promote'] or len(trials)!=4 or not all(x['valid'] and x['external'] and x['errors']==x['timeouts']==0 for x in trials):
        raise ValueError('revisit interpretation of sender calibration')
    ranges = {arm: [100*x['pacing'] for x in trials if x['arm']==arm] for arm in ('sync','sqpoll')}
    if not all(len(x)==2 for x in ranges.values()):
        raise ValueError('missing paired sender timings')
    sender_text = ('At 200k operations/s two new paired schedules put '
                   f"{min(ranges['sync']):.1f}--{max(ranges['sync']):.1f}"+r'\% of full writes within 20\,$\mu$s '
                   'with synchronous sending and '+f"{min(ranges['sqpoll']):.1f}--{max(ranges['sqpoll']):.1f}"
                   +r"\% with an io\_uring polling thread on each sender core's SMT sibling.")
    slide = slide.replace('A 12-core client also missed this requirement at 200k.',
                          'At 200k, two fresh pairs reached 96.4--96.5\\% synchronous and 89.4--89.5\\% with a polling sender.')
    write(SLIDES/'cache-result-slides.tex',slide)
    first=cells[0];last=cells[-1]
    prose=r"""\section{From evenly spaced echo to a high-rate cache}
The echo control left little opportunity to collect several sockets per wait. To test a busier event loop we integrated the copied interface into Memcached 1.6.24. Both modes use the copied-interface Junction runtime. A run-time option in the same Memcached executable selects ordinary libevent or native receive. The parser, cache, TCP sends, one worker and server resource assignment are common. The client uses 1,200 persistent connections with open-loop Poisson arrivals, 99.8\% GET, 0.2\% SET, twenty-byte keys and two-byte values. Shenango motivates the operation mix and connection count. IX motivates bounding each connection to four outstanding requests. This controlled USR-inspired workload uses uniform keys and one multicore client.
\par
At 200,000 offered operations/s, the late instrumented window contained """+f'{d[1]:,}'+r""" waits. Of these, """+f'{d[2]:.1f}'+r"""\% served several connections. The parser completed """+f'{d[3]:.2f}'+r""" commands per retained wait. The ring covered """+f'{d[4]:.1f}'+r"""\% of measured commands on that run. This provides direct evidence of cross-connection batching under the cache traffic. It is a selected late window and its timing cannot serve as a production performance measurement.
\par
Separate runs without per-return tracing used five counterbalanced pairs at each of 70,700, 73,800 and 77,100 offered operations/s. At """+f"{first[0]:,}"+r""" offered operations/s, mean p99 was """+f"{first[1]['p99']:.1f}"+r"""\,$\mu$s for ordinary libevent and """+f"{first[2]['p99']:.1f}"+r"""\,$\mu$s for the native path. At """+f"{last[0]:,}"+r""" the corresponding values were """+f"{last[1]['p99']:.1f} and {last[2]['p99']:.1f}"+r"""\,$\mu$s. The 30 held runs eventually validated 17,710,494 GETs and SETs, including 56 replies after the throughput window. Figure~\ref{fig:cache-calibration} shows the nine calibration rates from 10,000 to 200,000 offered ops/s. At 200,000 both modes completed about 200,019 ops/s. Intended-arrival p99 was 133.1 $\mu$s for libevent and 129.9 $\mu$s for native in this one pair. Only 96.50\% and 96.17\% of full writes, respectively, met the 20-$\mu$s dispatch allowance. The protocol requires 99\%. At the three offered rates the native path's median paired foreground CPU change was $+0.56$, $+0.59$ and $+0.10$\%, respectively, adding an approximately one-core poller to each configuration. The 200k diagnostic reported 38.63\% multi-socket waits over its whole epoch and 96.43\% timely writes. In every held block the client missed its timing gate before we could establish an upper bound on libevent capacity. Peak capacity remains unresolved. \ev{artifacts/extension-2026-12-02/memcached-waitrecv/analysis/curves.csv}{Per-run measurements} and \ev{artifacts/extension-2026-12-02/memcached-waitrecv/review/held-independent/RESULT.md}{independent held audit}. Both modes passed a physical two-byte pipelined functional check; both timed out during a separate slow-reader test with 96-KiB values.
\begin{figure*}[t]
\centering\includegraphics[width=.76\textwidth]{cache-curves.pdf}
\caption{One calibration run per mode at each offered load. Throughput counts validated completions in the measurement window. Hollow symbols mark runs in which fewer than 99\% of full writes met the 20-$\mu$s dispatch allowance. The p99 target is 200 $\mu$s. The repeat pairs and instrumented batching trace are separate.}
\label{fig:cache-calibration}
\end{figure*}
"""
    prose=prose.replace('Both modes passed a physical',sender_text+' A twelve-core synchronous layout also missed the 99\\% threshold. Both modes passed a physical')
    write(SLIDES/'cache-extension.tex',prose)
if __name__=='__main__':main()

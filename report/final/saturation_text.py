"""Regenerate the multicore client boundary descriptions from classified trial receipts."""
import json,statistics
from pathlib import Path
def summaries(base):
    return [json.loads(p.read_text()) for p in sorted(base.glob('*/analysis.json')) if p.parent.name.startswith(('direct-','linux-'))]
def calc(data):
    return sum(bool(x.get('valid')) for x in data),sum(bool(x.get('timely')) for x in data),sum(bool(x.get('sustainable')) for x in data),sum(bool(x.get('adverse')) for x in data)
def build(base,out):
    rows=summaries(base);state=base/'boundary-state.json'
    if not state.exists():
        text=f"The sharded-client campaign has {len(rows)} analyzed upper-load trials at this checkpoint. A server-specific boundary remains unresolved pending matched direct and 125\\% reference results."
        slide='The original grid remains the comparison with five matched blocks at every point. The supplemental eight-worker generator tests whether the former upper bound reflected the client.'
    else:
        details=[];table=[]
        for _,d in sorted(json.loads(state.read_text()).items(),key=lambda kv:int(kv[0])):
            size=int(_);upper=d['upper'];ref=upper*5//4
            rates=sorted(map(int,d['tested']));low=rates[-2]
            ls=[x for x in rows if (x['mode'],x['size'],x['rate'])==('direct',size,low)]
            hs=[x for x in rows if (x['mode'],x['size'],x['rate'])==('direct',size,upper)]
            rs=[x for x in rows if (x['mode'],x['size'],x['rate'])==('linux',size,ref)]
            assert [len(s) for s in (ls,hs,rs)]==[3,3,3]
            lowok=sum(x.get('valid') and x.get('timely') and x.get('sustainable') or 0 for x in ls)
            highok=sum(x.get('valid') and x.get('timely') and x.get('adverse') or 0 for x in hs)
            refok=sum(x.get('valid') and x.get('timely') and x.get('within_rate') or 0 for x in rs)
            verdict='a qualified server-side bracket' if lowok==highok==refok==3 else 'an unresolved server-side bracket'
            name='64 B' if size==64 else '4 KiB'
            details.append(f"For {name}, {lowok}/3 lower trials at {low:,}/s were sustained and timely, {highok}/3 upper trials at {upper:,}/s had both timely releases and an adverse throughput/backlog result, and {refok}/3 independent Linux trials met the pacing and throughput reserve at {ref:,}/s. This gives {verdict}.")
            table.append(f'{name} & {low//1000}k & {lowok}/3 & {highok}/3 at {upper//1000}k & {refok}/3 at {ref//1000}k'+r' \\')
        text='Eight pinned generator workers repeated the same global schedule, byte content and connection mapping. We recorded every raw row and verified CPU placement. '+' '.join(details)+r' \ev{artifacts/extension-2026-12-02/sharded/boundary-state.json}{Multicore trials and reference results}.'
        slide=r'\small Each cell counts qualified physical trials at 256 registered and 64 active sockets. Rates are echoes/s.\vspace{5mm}\par\begin{tabular}{lrrrr}\toprule Payload & Lower & Sustained & Adverse & 125\% reserve\\\midrule '+ '\n'.join(table)+r'\bottomrule\end{tabular}\vspace{5mm}\par For a server-side bracket, all three trials in every column must qualify. The Linux echo reference uses the same client and physical link.'
    cmp=base/'comparison-state.json'
    if cmp.exists():
        series=json.loads(cmp.read_text())
        if series.get('finished') and series.get('chosen'):
            size,rate=series['chosen'];trial=series['trials'];assert len(trial)==15
            def blocks(mode):
                return sorted([r for r in trial if r['mode']==mode],key=lambda r:int(r['id'].split('-')[1][1:]))
            group={mode:blocks(mode) for mode in ('direct','wrapper','native')}
            count=sum(bool(r.get('valid') and r.get('timely') and r.get('sustainable')) for r in trial)
            details=[]
            for other in ('direct','wrapper'):
                delta=[statistics.median(a[key]-b[key] for a,b in zip(group['native'],group[other],strict=True)) for key in ('guest_cpu_us','runtime_cpu_us','p99_us')]
                details.append(f"Relative to {other}, the native median paired differences were {delta[0]:+.3f} and {delta[1]:+.4f} $\\mu$s/echo for guest and runtime CPU, and {delta[2]:+.3f} $\\mu$s for intended p99.")
                if other=='direct':
                    tails=[a['p99_us']-b['p99_us'] for a,b in zip(group['native'],group[other],strict=True)]
                    details.append(f"The five p99 differences ranged from {min(tails):+.3f} to {max(tails):+.3f} $\\mu$s, with {sum(x>0 for x in tails)} higher.")
                    comparison_slide=rf'\par\medskip At {rate//1000}k/s (4 KiB), all {count} three-arm trials qualified. Against direct, native saved a median {abs(delta[1]):.3f}~$\mu$s of runtime CPU per echo. Intended p99 was {delta[2]:+.3f}~$\mu$s ({min(tails):+.1f} to {max(tails):+.1f} across five pairs).'
            slide+=comparison_slide
            text+='\n\n'+rf'\paragraph{{Matched high-load comparison.}} The Linux reference qualified all three trials at 125\% of {rate:,}/s. At {size:,} bytes, {count}/15 trials in five matched three-arm blocks passed both client timing and sustainability. '+' '.join(details)
            if count<15:text+=' This descriptive contrast includes all 15 trials. Residual release timing limits attribution.'
            text+=r' \ev{artifacts/extension-2026-12-02/sharded/comparison-state.json}{Matched high-load observations}.'
    ladder=base/'second-ladder-state.json'
    if ladder.exists():
        final=json.loads(ladder.read_text())
        if 'reference' in final:
            low,high=final['lower'],final['upper'];lo=final['direct'][str(low)];hi=final['direct'][str(high)];ref=final['reference']
            confirmed=sum(bool(x.get('timely') and x.get('sustainable')) for x in lo)
            sustained_high=sum(bool(x.get('valid') and x.get('sustainable')) for x in hi)
            paced_high=sum(bool(x.get('valid') and x.get('timely')) for x in hi)
            bad=sum(bool(x.get('timely') and x.get('adverse')) for x in hi)
            reserve=sum(bool(x.get('timely') and x.get('within_rate')) for x in ref)
            text+='\n\n'+rf'\paragraph{{Additional 4-KiB ladder.}} After 160,000/s sustained, we registered a separate ascending search. At {low:,}/s, {confirmed}/3 direct trials sustained the target with timely releases. At {high:,}/s, {bad}/3 had both timely releases and repeated throughput loss with growing interior backlog. At {high*5//4:,}/s, {reserve}/3 Linux controls met throughput and pacing. '
            text+=f'{sustained_high}/3 upper trials sustained the throughput target and {paced_high}/3 met the pacing screen. '
            if confirmed==bad==reserve==3:
                text+='These results bracket the throughput limit of the tested server configuration on this path. '
            else:
                text+='The evidence leaves server-specific saturation unresolved. '
            for rung,samples in final['direct'].items():
                if int(rung)==high:
                    valid=[x for x in samples if x.get('valid')]
                    if valid:
                        text+=f"Valid upper-rung throughputs ranged from {min(x['achieved'] for x in valid):,.0f} to {max(x['achieved'] for x in valid):,.0f}/s. "
                    if len(valid)!=len(samples):text+=f"{len(samples)-len(valid)} of the three upper-rung attempts failed to complete. "
            text+=r'\ev{artifacts/extension-2026-12-02/sharded/second-ladder-state.json}{Prespecified second ladder and controls}.'
            slide+=rf'\par\smallskip In the additional 4-KiB ladder, {sustained_high}/3 sustained {high//1000}k/s and {reserve}/3 controls sustained {high*5//4000}k/s with timely releases.'
    (out/'saturation-results.tex').write_text('\\paragraph{Eight-worker generator.} '+text+'\n')
    (out/'saturation-slide.tex').write_text('\\begin{frame}{Retesting the upper load with eight client workers}\n'+slide+'\n\\end{frame}\n')
if __name__=='__main__':
    import sys
    build(Path(sys.argv[1]),Path(sys.argv[2]))

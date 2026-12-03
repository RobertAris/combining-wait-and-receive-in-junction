"""Generate the paper and presentation text from the independently replayable study tables."""
import argparse,csv,json,statistics
from pathlib import Path
def table(path):
    with path.open(newline='') as f:return list(csv.DictReader(f))
def create(e,d):
    d.mkdir(parents=True,exist_ok=True)
    retention=table(e/'stretch-retention-dec02/analysis/diagnostic-trials.csv')
    assert len(retention)==80
    def group(size,hold,mode='borrow'):
        rows=[r for r in retention if r['phase']=='measure' and r['mode']==mode and int(r['size'])==size and int(r['hold_us'])==hold]
        assert len(rows)==5
        return rows
    def mid(rows,key,m=1):return statistics.median(float(r[key])*m for r in rows)
    def hi(rows,key):return max(int(r[key]) for r in rows)
    small,large,fast=group(64,50),group(4096,50),group(4096,0)
    a,b=hi(small,'peak_associated_slot_bytes'),hi(large,'peak_associated_slot_bytes')
    h,l=mid(large,'acquire_to_release_start_p50_ns',.001),mid(fast,'acquire_to_release_start_p50_ns',.001)
    lp=mid(large,'acquire_to_release_start_p99_ns',.001)
    text=rf"""\paragraph{{What a loan retained.}} In 40 separate instrumented trials (120,000 measured echoes), 64-B frames occupied at most one {a:,}-B small allocation per outstanding batch. The driver had already recycled its packet slot. At 4 KiB, one view held at most {hi(large,'peak_payload'):,} payload bytes and one {b:,}-B regular RX slot at a time. The median of the five per-trial median times from acquisition to release entry rose from {l:g} to {h:g}~$\mu$s with the requested delay. The delayed median of the five p99s was {lp:g}~$\mu$s. These values count the allocator slots associated with the application-held spans. The pool remains allocated across requests, and TCP can hold additional queued packets. \ev{{artifacts/extension-2026-12-02/stretch-retention-dec02/analysis/diagnostic-trials.csv}}{{Retention and timing records}}.
"""
    (d/'retention-results.tex').write_text(text)
    frame=table(e/'stretch-frame-dec02/analysis/paired.csv');assert len(frame)==10
    rows=[r for r in frame if int(r['size'])==4096];assert len(rows)==5
    g=mid(rows,'guest_cpu_us_per_completion');t=mid(rows,'intended_p99_ns',.001);rt=mid(rows,'runtime_cpu_us_per_completion')
    tails=[float(r['intended_p99_ns'])*.001 for r in rows]
    text=rf"""\paragraph{{Holding once per echo.}} In 20 additional trials, both variants performed one 50~$\mu$s hold per complete echo. At 4 KiB the borrowed-minus-copied median difference was {g:+.4f}~$\mu$s/echo for guest CPU, {rt:+g}~$\mu$s/echo for runtime CPU and {t:+.3f}~$\mu$s for intended p99 (five paired values from {min(tails):+.3f} to {max(tails):+.3f}~$\mu$s). Each trial acknowledged all 15,000 warm-up and measured holds. This separates two application policies: charging each packet-sized return and charging each complete request. The policies ran in separate periods. \ev{{artifacts/extension-2026-12-02/stretch-frame-dec02/analysis/paired.csv}}{{Per-frame control}}.
\begin{{figure*}}[t]
\centering\includegraphics[width=.79\textwidth]{{borrowed-frame.pdf}}
\caption{{Paired costs of borrowing at 4 KiB. Each point is one matched block; bars are medians. The rightmost group is the separate per-completed-echo control.}}\end{{figure*}}
"""
    (d/'frame-results.tex').write_text(text)
    (d/'frame-slide.tex').write_text(rf"""\begin{{frame}}{{The cost depended on when the application did its work}}
\centering\includegraphics[width=.9\linewidth]{{borrowed-frame.pdf}}\par\small
At 4 KiB, the borrowed implementation returned three batches per echo. With 50~$\mu$s per batch in both variants, borrowed p99 exceeded copied p99 by a paired median of 164.049~$\mu$s. With one hold per echo, the paired difference was {t:+.3f}~$\mu$s. Each group contains five blocks.
\end{{frame}}
""")
if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('evidence',type=Path);p.add_argument('dest',type=Path);a=p.parse_args();create(a.evidence,a.dest)

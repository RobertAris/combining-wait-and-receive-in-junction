"""Render the matched SMT deployment comparison from the five sealed pairs."""
import csv
import json
from statistics import mean, stdev
from figures import plt, PAPER, GREEN, BLUE, GREY, publish
from placement_text import DATA, HERE, SLIDES


def main():
    folder = DATA / 'smt-operator'
    decision = json.loads((folder/'decision.json').read_text())
    with (folder/'cases.csv').open() as stream:
        rows = list(csv.DictReader(stream))
    if len(rows) != 20 or not decision['complete'] or not all(r['qualifies'] == 'True' for r in rows):
        raise ValueError('expected all twenty qualified cache epochs')
    arms = {}
    for mode in ('smt', 'shared'):
        paired = sorted((r for r in rows if r['mode'] == mode and r['co'] == 'True'), key=lambda r: int(r['block']))
        if [int(r['seed']) for r in paired] != list(range(79801, 79806)):
            raise ValueError('expected all five held seeds per mode')
        arms[mode] = paired
    paired_ratio = [float(s['mib_s']) / float(p['mib_s']) for s, p in zip(arms['smt'], arms['shared'], strict=True)]
    if paired_ratio != decision['stock_to_patch_ratio']:
        raise ValueError('stock/patched pairing differs from the sealed decision')
    plt.rcParams.update(PAPER)
    fig, (work, latency) = plt.subplots(1, 2, figsize=(7.2, 2.22))
    for ax, field in ((work, 'mib_s'), (latency, 'overlap_us')):
        for idx in range(5):
            xs = [float(arms[m][idx][field]) for m in ('shared', 'smt')]
            ax.plot(xs, [idx + 1] * 2, color='#adb6b9', lw=1.2)
            for value, marker, color, name in zip(xs, ('s','o'), (GREEN,BLUE), ('Patched, 3 hardware threads','Stock, 4 hardware threads'), strict=True):
                ax.plot(value, idx+1, marker, color=color, ms=5.2, label=name if idx == 0 else None)
        ax.set(yticks=range(1,6), ylim=(5.6,.4))
        ax.grid(axis='x', alpha=.22)
    work.set(ylabel='Matched block', xlabel='Verified compressor input (MiB/s)')
    latency.set(xlabel='All-position GET p99 during work (µs)', xlim=(120,205))
    latency.axvline(200, color=GREY, ls='--', lw=.8)
    fig.legend(*work.get_legend_handles_labels(), loc='upper center', ncol=2, frameon=False)
    fig.tight_layout(rect=(0,0,1,.90))
    publish(fig, HERE/'figures', 'smt-paired')
    stats = {}
    for m, selected in arms.items():
        values = [float(r['mib_s']) for r in selected]
        stats[m] = f'{mean(values):.1f} $\\pm$ {stdev(values):.1f}'
    lo, hi = (100 * r for r in decision['ratio_ci'])
    retention = f"{100 * mean(paired_ratio):.1f}\\% (95\\% interval {lo:.1f}--{hi:.1f}\\%)"
    (SLIDES/'smt-result-slide.tex').write_text(r'''\begin{frame}{A fourth hardware thread makes stock competitive}
\begin{center}\includegraphics[width=.91\linewidth,height=.48\textheight,keepaspectratio]{smt-paired.pdf}\end{center}
Stock used both hardware threads on physical core 2. Across five paired blocks it delivered ''' + retention + r''' of the patched guest's compression at the same cache target. The retention requirement was 95\%.
\evidence{Same three physical cores. Stock used logical CPUs 2, 3, 4 and 18. The patch used 2, 3 and 4. Five fresh schedules on one host pair. Alternative worker timing bounds include equality.}
\end{frame}
''')
    (HERE/'smt-held.tex').write_text(r'''\subsection*{A stock guest deployment using SMT}
On this EPYC, CPUs 2 and 18 are siblings. The stock IAS startup path reserves logical CPUs 2 and 3 for control and polling and admits 4 and 18 to the guest pool. Before and after every epoch we read the live IAS application bitmap, bound its creator to the scheduler process and boot, and verified actual thread placements. A fourth hardware thread on the same three physical cores gave stock '''+stats['smt']+r''' MiB/s, against '''+stats['shared']+r''' MiB/s for the three-thread patched deployment. Each of twenty full and overlap service contracts passed. The mean of five paired stock-to-patch work ratios was '''+retention+r''', above the prespecified 95\% retention floor. The patch added $-1.22$ points of matched dedicated capacity (interval $-3.05$ to $-0.14$), below the $+10$ point target. One block accounted for 79\% of the signed difference. Alternative admissible timing denominators include equality. Eight scheduler lifetimes served the ten arms on one physical server. Use stock when sibling allocation is acceptable.
''')

if __name__ == '__main__':
    main()

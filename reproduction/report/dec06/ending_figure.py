"""Plot the frozen two-sender service calibration and fresh held results."""

import argparse
import json
from pathlib import Path
from sys import float_info

import matplotlib

matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.ticker import LogLocator


ARMS = {
    'libevent': ('Ordinary (libevent)', '#995000', '-'),
    'native': ('Native', '#176485', '--'),
}
CALIBRATION_RATES = (400000, 500000, 525000, 550000, 575000, 600000, 640000)
PARENT_RATES = (500000, 640000)
SUPPLEMENT_RATES = (525000, 575000)
PARENT_SEEDS = range(110701, 110706)
SUPPLEMENT_SEEDS = range(110901, 110906)
TARGET = 200
ZOOM = (150, 260)


def _nonnegative_number(value):
    return type(value) in (int, float) and 0 <= value <= float_info.max


def _closed_rows(report, cohort, rates, cases, *, seeds=None, reference=None):
    source = report.get(cohort)
    if not isinstance(source, list):
        raise ValueError(f'{cohort} must be a list of assignments')

    remaining = {(rate, arm, seed) for rate in rates for arm in ARMS
                 for seed in (seeds if seeds is not None else (None,))}
    rows = []
    for row in source:
        if not isinstance(row, dict):
            raise ValueError(f'{cohort} assignment must be an object')
        case, arm, rate, seed = (row.get(key) for key in ('case', 'arm', 'rate', 'seed'))
        if not isinstance(case, str) or not case.strip() or case in cases:
            raise ValueError(f'{cohort} has an invalid or duplicate case id: {case!r}')
        if not isinstance(arm, str) or arm not in ARMS:
            raise ValueError(f'{case}: unexpected arm {arm!r}')
        if type(rate) is not int or type(seed) is not int:
            raise ValueError(f'{case}: rate and seed must be integers')
        assignment = (rate, arm, seed if seeds is not None else None)
        if assignment not in remaining:
            raise ValueError(f'{case}: extra or duplicate {cohort} assignment {assignment}')

        status = row.get('status')
        if status not in ('replayed', 'acquisition failure'):
            raise ValueError(f'{case}: assignment is not closed: {status!r}')
        latency = row.get('p99_us')
        if latency is not None and not _nonnegative_number(latency):
            raise ValueError(f'{case}: p99_us must be finite and nonnegative')

        eligible = False
        if status == 'acquisition failure':
            latency = None
        else:
            if 'p99_us' not in row:
                raise ValueError(f'{case}: missing p99_us for replayed assignment')
            gate = 'timing_and_genuine_headroom' if reference is None else 'qualified'
            eligible = row.get(gate)
            if type(eligible) is not bool:
                raise ValueError(f'{case}: {gate} must be a boolean')
            if reference is not None:
                offered = row.get('offered')
                if not _nonnegative_number(offered):
                    raise ValueError(f'{case}: offered must be finite and nonnegative')
                eligible = eligible and 4 * reference >= 5 * offered

        rows.append(dict(case=case, arm=arm, rate=rate, seed=seed, cohort=cohort,
                         p99_us=latency, eligible=eligible, status=status))
        remaining.remove(assignment)
        cases.add(case)
    if remaining:
        raise ValueError(f'{cohort} is missing {len(remaining)} assignments, '
                         f'including {min(remaining)}')
    return rows


def points(parent, supplement):
    """Validate all frozen assignments and retain observed and unavailable p99s."""
    if not isinstance(parent, dict) or not isinstance(supplement, dict):
        raise ValueError('both reports must be objects')
    if supplement.get('stage') != 'complete':
        raise ValueError('supplement must be complete')
    reference = supplement.get('reference')
    if not isinstance(reference, dict) or not _nonnegative_number(reference.get('offered')):
        raise ValueError('supplement reference.offered must be finite and nonnegative')

    offered = reference['offered']
    cases = set()
    calibration = _closed_rows(supplement, 'calibration', CALIBRATION_RATES, cases,
                               reference=offered)
    original = _closed_rows(parent, 'held', PARENT_RATES, cases, seeds=PARENT_SEEDS)
    additional = _closed_rows(supplement, 'held', SUPPLEMENT_RATES, cases,
                              seeds=SUPPLEMENT_SEEDS, reference=offered)
    return calibration + original + additional


def _mark(ax, row, x, y, marker, size, **kwargs):
    color = ARMS[row['arm']][1]
    eligible = row['eligible']
    ax.plot(x, y, ls='none', marker=marker, ms=size, markeredgecolor=color,
            markerfacecolor=color if eligible else 'white', markeredgewidth=.75,
            zorder=4 if eligible else 5, **kwargs)


def figure(rows, output: Path):
    """Write a two-panel PDF with nominal loads and all reportable held tails."""
    calibration = [row for row in rows if row['cohort'] == 'calibration']
    held = [row for row in rows if row['cohort'] == 'held']
    missing_cal = sum(row['p99_us'] is None for row in calibration)
    missing_held = sum(row['p99_us'] is None for row in held)
    zeros_held = sum(row['p99_us'] == 0 for row in held)
    clipped_cal = sum(row['p99_us'] is not None and not ZOOM[0] <= row['p99_us'] <= ZOOM[1]
                      for row in calibration)

    notes = []
    if missing_cal or missing_held:
        notes.append(f'p99 unavailable for {missing_cal} calibration and {missing_held} fresh held cases.')
    if clipped_cal:
        notes.append('Triangles indicate calibration p99 outside the zoom range.')
    if zeros_held:
        notes.append(f'Lower strip: {zeros_held} fresh held observations at 0 µs (outside logarithmic axis).')

    # Reserve footer space for the legend and any data availability notes.
    footer = .16 * len(notes)
    height = 3.1 + footer
    fig, (zoom, full) = plt.subplots(1, 2, figsize=(7, height),
                                    gridspec_kw={'width_ratios': (1.15, 1)})
    fig.subplots_adjust(left=.092, right=.983, bottom=(.84 + footer) / height,
                        top=1 - .31 / height, wspace=.34)
    zoom.set(title='Calibration and fresh held · zoom', ylabel='Intended-arrival p99 (µs)',
             ylim=ZOOM)
    zoom.set_yticks((160, 180, 200, 220, 240, 260))
    full.set(title='Fresh held by load · full range', ylabel='Intended-arrival p99 (µs, log scale)')
    full.set_yscale('log', nonpositive='mask')
    full.yaxis.set_major_locator(LogLocator(base=10, numticks=6))
    full.margins(y=.08)

    held_rates = sorted(PARENT_RATES + SUPPLEMENT_RATES)
    groups = {rate: index for index, rate in enumerate(held_rates)}
    zoom.set_xticks([rate // 1000 for rate in CALIBRATION_RATES])
    zoom.set_xlim(CALIBRATION_RATES[0] / 1000 - 17, CALIBRATION_RATES[-1] / 1000 + 17)
    full.set_xticks(list(groups.values()), [rate // 1000 for rate in held_rates])
    full.set_xlim(-.55, len(groups) - .45)
    for ax in (zoom, full):
        ax.set_xlabel('Nominal offered load (thousand ops/s)', fontsize=8, labelpad=5)
        ax.title.set_fontsize(9)
        ax.yaxis.label.set_size(8)
        ax.tick_params(labelsize=7, length=3, pad=2.5)
        ax.tick_params(axis='y', which='minor', length=1.5)
        ax.spines[['top', 'right']].set_visible(False)
        ax.set_axisbelow(True)
        ax.grid(axis='y', color='.9', linewidth=.5)
        ax.axhline(TARGET, color='.36', ls=':', lw=1, zorder=1)

    sides = dict(zip(ARMS, (-1, 1)))
    for arm, (_, color, line) in ARMS.items():
        selected = sorted((row for row in calibration if row['arm'] == arm),
                          key=lambda row: row['rate'])
        x = [row['rate'] / 1000 + 1.5 * sides[arm] for row in selected]
        # A missing or clipped point leaves a gap rather than drawing an
        # apparent trend through the visible range.
        y = [row['p99_us'] if row['p99_us'] is not None and ZOOM[0] <= row['p99_us'] <= ZOOM[1]
             else float('nan') for row in selected]
        zoom.plot(x, y, color=color, ls=line, lw=1.1, zorder=2)
        for load, row in zip(x, selected):
            latency = row['p99_us']
            if latency is None:
                continue
            if ZOOM[0] <= latency <= ZOOM[1]:
                _mark(zoom, row, load, latency, 'D', 4.3)
            else:
                upper = latency > ZOOM[1]
                edge_load = row['rate'] / 1000 + 3 * sides[arm]
                _mark(zoom, row, edge_load, 1.015 if upper else -.015,
                      '^' if upper else 'v', 4.6, transform=zoom.get_xaxis_transform(),
                      clip_on=False)

    # Both arms of each seed share the same offset slot on both panels.
    slots = {seed: index - 2 for seeds in (PARENT_SEEDS, SUPPLEMENT_SEEDS)
             for index, seed in enumerate(seeds)}
    for row in held:
        latency = row['p99_us']
        if latency is None:
            continue
        slot, side = slots[row['seed']], sides[row['arm']]
        if ZOOM[0] <= latency <= ZOOM[1]:
            load = row['rate'] / 1000 + 4.75 * slot + 1.2 * side
            _mark(zoom, row, load, latency, 'o', 3.05)
        load_group = groups[row['rate']] + .18 * slot + .045 * side
        if latency > 0:
            _mark(full, row, load_group, latency, 'o', 3.05)
        else:
            _mark(full, row, load_group, -.018, 'o', 3.05,
                  transform=full.get_xaxis_transform(), clip_on=False)

    handles = [Line2D([], [], color=color, ls=line, label=label)
               for label, color, line in ARMS.values()]
    handles.extend([
        Line2D([], [], color='.3', marker='D', ms=4.3, label='Calibration'),
        Line2D([], [], color='.3', ls='none', marker='o', ms=3.05, label='Fresh held'),
        Line2D([], [], color='.3', ls='none', marker='o', ms=4, label='Qualified'),
        Line2D([], [], color='.3', ls='none', marker='o', ms=4, markerfacecolor='white',
               label='Failed timing or other gates'),
        Line2D([], [], color='.36', ls=':', label='200 µs target'),
    ])
    fig.legend(handles=handles, ncol=4, loc='lower center', frameon=False, fontsize=7,
               bbox_to_anchor=(.5, (.08 + footer) / height))
    for index, note in enumerate(notes):
        fig.text(.5, (.07 + .16 * (len(notes) - 1 - index)) / height, note,
                 fontsize=7, ha='center')
    try:
        fig.savefig(output, format='pdf', metadata={'CreationDate': None})
    finally:
        plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('parent', type=Path, metavar='ending-results.json')
    parser.add_argument('supplement', type=Path, metavar='service-bracket.json')
    parser.add_argument('output', type=Path, metavar='output.pdf')
    args = parser.parse_args()
    figure(points(json.loads(args.parent.read_bytes()), json.loads(args.supplement.read_bytes())),
           args.output)


if __name__ == '__main__':
    main()

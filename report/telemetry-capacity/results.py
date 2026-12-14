"""Recalculate matched throughput changes from the independently checked timing bounds."""
import itertools
import json
from collections import defaultdict
from pathlib import Path
from statistics import mean, median

def sufficient(control, offer):
    return (control.get('operational_valid') and control['eof'] == 256
            and control['assignment']['rate'] >= offer and all(
                control['counts'][role][kind][0] * (4 if role == 'aggregate' else 8) >= 25 * offer
                for role in ('A', 'B', 'aggregate') for kind in ('written_window', 'validated_window')
            ))

def summarize(data):
    controls = {r['case']: r for r in data['linux_controls']}
    guests = {r['case']: r for r in data['guest_trials']}
    windows = sorted(data['scored_intervals'])
    assert all(start < end for start, end, _ in windows)
    assert all(a[1] <= b[0] for a, b in zip(windows, windows[1:]))
    for row in guests.values():
        for ids in row.get('matching_reserve_cases', []):
            triplet = [controls[i] for i in ids]
            assert {r['assignment']['rep'] for r in triplet} == {1, 2, 3}
            assert len({(r['reference_host'], r['reference_boot'], r['assignment']['rate'],
                         r['assignment']['commanded_rate']) for r in triplet}) == 1
            assert all(r['cohort'] == row['cohort'] and r['configuration'] == row['configuration']
                       and sufficient(r, row['assignment']['rate']) for r in triplet)

    cells = defaultdict(list)
    for pair in data['checked_pairs']:
        cells[pair['cohort'], pair['phase'], pair['rate']].append(pair)
        if not pair['complete']:
            print('Incomplete pair', pair['cohort'], pair['rate'], 'block', pair['block'], pair['reason'])
            for name in pair['cases']:
                row = guests.get(name)
                if row:
                    print(' ', name, 'valid' if row['valid'] else 'invalid', row.get('errors', []),
                          'five-second validated bounds', row.get('validated_in_window'))
                else:
                    print(' ', name, 'no decoded trial')

    for (cohort, phase, rate), pairs in sorted(cells.items()):
        complete = sorted((p for p in pairs if p['complete']), key=lambda p: p['block'])
        if not complete:
            continue
        sets = {'direct': set(), 'native': set()}
        numerical = {'direct': set(), 'native': set()}
        delta = []
        cpu_saving = []
        for pair in complete:
            arms = {guests[n]['assignment']['mode']: guests[n] for n in pair['cases']}
            assert set(arms) == set(sets)
            for mode, row in arms.items():
                assert row['valid'] and row['assignment']['seed'] == pair['seed']
                assert row['assignment']['rate'] == rate and row['cohort'] == cohort
                sets[mode].add(row['capacity_use'])
                numerical[mode].add(row['classification'])
            delta.append(arms['native']['validated_in_window'][0] - arms['direct']['validated_in_window'][0])
            cpu_per_record = {}
            for mode, trial in arms.items():
                low, high = trial['validated_in_window']
                cpu = trial['guest_cpu_ns']
                cpu_per_record[mode] = (cpu['lower']/high, cpu['upper']/low)
            direct, native = cpu_per_record['direct'], cpu_per_record['native']
            cpu_saving.append((100*(1-native[1]/direct[0]), 100*(1-native[0]/direct[1])))
        print(cohort, phase, rate, f'{len(complete)} complete pairs', 'numeric', {k: sorted(v) for k, v in numerical.items()},
              'capacity evidence', {k: sorted(v) for k, v in sets.items()})
        if phase == 'held' and len(pairs) == 6 and [p['block'] for p in complete] == list(range(1, 7)):
            assert len({(p['configuration'], p['selected_release_sha256']) for p in complete}) == 1
            assert all(p['selected_release_sha256'] for p in complete)
            print('  Median paired guest CPU saving, percent bounds',
                  [median(z[0] for z in cpu_saving), median(z[1] for z in cpu_saving)])
            extreme = sum(abs(sum(s*x for s, x in zip(signs, delta))) >= abs(sum(delta))
                          for signs in itertools.product((-1, 1), repeat=6))
            print('  Native minus direct records/s, median, mean and range', median(delta)/5,
                  mean(delta)/5, [min(delta)/5, max(delta)/5], 'positive/zero/negative pairs',
                  [sum(x > 0 for x in delta), delta.count(0), sum(x < 0 for x in delta)],
                  'exact two-sided sign-flip p', extreme/64)

if __name__ == '__main__':
    summarize(json.loads(Path(__file__).with_name('telemetry-trials.json').read_bytes()))

"""Recalculate the paired wait-cap interaction from the timed echo rows."""
import csv
from pathlib import Path
from statistics import median

def main():
    path = Path(__file__).with_name('echo-cap-trials.csv')
    blocks = {}
    with path.open(newline='') as source:
        for row in csv.DictReader(source):
            if row['phase'] != 'held':
                continue
            block = blocks.setdefault(int(row['block']), {})
            key = int(row['cap']), row['arm']
            assert key not in block
            block[key] = row
    assert set(blocks) == set(range(1, 7))
    percent = {1: [], 8: []}
    interactions = []
    for block in blocks.values():
        assert len(block) == 4 and len({r['stream_sha256'] for r in block.values()}) == 1
        saving = {}
        for cap in (1, 8):
            direct = float(block[cap, 'direct']['cpu_ns_per_echo'])
            native = float(block[cap, 'fused']['cpu_ns_per_echo'])
            saving[cap] = direct - native
            percent[cap].append(100 * saving[cap] / direct)
        interactions.append(saving[8] - saving[1])
    for cap, values in percent.items():
        print(f'Cap {cap}: median paired guest CPU saving {median(values):.2f}%')
    print(f'Interaction {median(interactions):+.3f} ns/echo, range '
          f'{min(interactions):+.3f} to {max(interactions):+.3f}, '
          f'{sum(x > 0 for x in interactions)}/{len(interactions)} positive')

if __name__ == '__main__':
    main()

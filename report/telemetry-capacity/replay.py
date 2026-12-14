"""Reproduce the two telemetry SVGs from per-profile in-window call-stack counts."""
import argparse
from collections import Counter
import hashlib
import importlib.util
import json
from pathlib import Path

here = Path(__file__).resolve().parent
root = here.parents[1]
source = root / 'artifacts/telemetry-profiles/ops/render-flames.py'
spec = importlib.util.spec_from_file_location('telemetry_renderer', source)
renderer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(renderer)

def reproduce(output):
    rows = json.loads((here / 'profile-counts.json').read_bytes())['profiles']
    assert len(rows) == 6
    by_mode = {'direct': Counter(), 'native': Counter()}
    for block in (1, 2, 3):
        pair = [r for r in rows if r['block'] == block]
        assert len(pair) == 2 and {r['mode'] for r in pair} == set(by_mode)
        assert len({r['seed'] for r in pair}) == 1
        for row in pair:
            assert row['rate'] == 6000000 and row['period'] == 7000019
            assert sum(row['folded'].values()) == row['user_samples']
            by_mode[row['mode']].update(row['folded'])
    files = renderer.render(by_mode, 6000000)
    for mode in by_mode:
        name = mode + '.svg'
        assert files[name] == (here / name).read_bytes(), name
    renderer.write_outputs(output, files)
    for name in sorted(files):
        print(hashlib.sha256(files[name]).hexdigest(), name)

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    reproduce(parser.parse_args().output)

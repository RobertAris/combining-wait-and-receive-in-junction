"""Validate the two eligibility decisions against a predeclared, independently tabulated rehearsal."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

here = Path(__file__).parent
source = Path(sys.argv[1])
oracle = json.loads((source/'qualification.json').read_text())
with tempfile.TemporaryDirectory() as temporary:
    tmp = Path(temporary)
    for engine in ('python', 'c-poll-v1'):
        expected = [r for r in oracle['trials'] if r['engine'] == engine and r['size'] == 64]
        assert len(expected) == 3
        eligible = all(r['valid'] and r['rate_within_2pct'] and r['origin_within_bound'] for r in expected)
        paths = [str(source/'runs'/r['trial']) for r in expected]
        output = tmp / (engine + '.json')
        cmd = [sys.executable, str(here/'qualify_controls.py'), '--candidate-rate', '1000', '--output', str(output), *paths]
        subprocess.run(cmd, check=True)
        result = json.loads(output.read_bytes())
        assert result['eligible'] is eligible and result['scope'] == 'development' and len(result['trials']) == 3
        for row, wanted in zip(result['trials'], expected):
            assert row['valid'] and row['study_key'] == wanted['trial']
            for key in ('p99_us','p99_shift_us','achieved_rps','release_lag_p999_us','max_outstanding_per_connection'):
                assert abs(row[key] - wanted[key]) < 1.e-8, (key, row[key], wanted[key])
        assert subprocess.run(cmd, capture_output=True).returncode != 0
        missing = tmp / (engine + '-missing.json')
        subprocess.run([*cmd[:5],str(missing),paths[0],paths[1],str(tmp/'absent')],check=True)
        report=json.loads(missing.read_bytes())
        assert report['eligible'] is False and len(report['trials']) == 3 and report['trials'][2]['valid'] is False
        duplicate = tmp / (engine + '-duplicate.json')
        dup = subprocess.run([*cmd[:5],str(duplicate),paths[0],paths[0],paths[1]],capture_output=True)
        assert dup.returncode != 0 or json.loads(duplicate.read_bytes())['eligible'] is False
print('All six genuine reserve controls agree with the independent estimates and group decisions. Incomplete and duplicate groups do not qualify.')

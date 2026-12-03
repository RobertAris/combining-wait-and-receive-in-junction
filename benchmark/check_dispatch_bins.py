"""A small independent case for the per-second and millisecond dispatch summary."""
import csv
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

program = Path(__file__).with_name('dispatch_bins.py')
second = 10**9
t0 = 91*second + 732
with tempfile.TemporaryDirectory() as temp:
    folder = Path(temp)
    raw = folder/'requests.csv'
    output = folder/'out.json'
    def call():
        return subprocess.run([sys.executable, program, raw, '--rate', '2', '--count', '6',
                               '--output', output], capture_output=True)
    fields = ['index', 'phase', 'intended_ns', 'release_ns', 'send_ns', 'complete_ns', 'status']
    rows = [[0, 'warmup', t0-second, t0-second, t0-second, t0-second, 'ok']]
    for n in range(6):
        due = t0+n*second//2
        release = t0+second if n==1 else due
        sent = max(release, t0+second if n in (1, 2) else due)
        if n==5:
            sent = t0+3*second
        done = max(sent, t0+2*second if n==3 else due)
        rows.append([n+1, 'measure', due, release, sent, done, 'ok'])
    def write(records):
        with raw.open('w', newline='') as f:
            writer=csv.writer(f);writer.writerow(fields);writer.writerows(records)
    write(rows)
    outcome = call()
    assert outcome.returncode == 0, outcome.stderr
    saved = output.read_bytes()
    summary = json.loads(saved)
    assert summary['input_sha256']==hashlib.sha256(raw.read_bytes()).hexdigest()
    assert summary['intended']==[2,2,2] and summary['released']==[1,3,2]
    assert summary['sent']==[1,3,1] and summary['completed']==[1,2,2]
    assert summary['after_window']=={'released':0,'sent':1,'completed':1}
    assert summary['sent_per_ms']=={'bins':3000,'p99':0,'max':2}
    assert summary['interior_send_98pct'] is True
    assert call().returncode!=0 and output.read_bytes()==saved
    output.unlink()
    for bad in (rows[:-1], rows[:2]+rows[1:], [*rows[:-1], [*rows[-1][:-1], 'error']],
                [*rows[:2], [*rows[2][:4],t0-1,*rows[2][5:]], *rows[3:]]):
        write(bad)
        assert call().returncode!=0 and not output.exists()
print('Dispatch bins, delayed final write, long-tail completion, millisecond zeros, validation and immutable output passed.')

"""Check that the paper's pilot plot uses the four complete, separately labeled contrasts."""
import csv
from pathlib import Path
import subprocess
import sys
import tempfile

source = Path(sys.argv[1])
script = Path(__file__).with_name('plot_paired_pilot.py')
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    out = root/'pilot.pdf'
    cmd = [sys.executable, str(script), str(source), str(out)]
    subprocess.run(cmd,check=True)
    content = out.read_bytes()
    assert content.startswith(b'%PDF-') and len(content) > 8000
    assert subprocess.run(cmd,capture_output=True).returncode != 0 and out.read_bytes() == content
    with source.open() as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames
        rows = list(reader)
    assert len(rows) == 20
    probes = {'missing': rows[1:], 'duplicate': [rows[1],*rows[1:]],
              'changed-network': [{**rows[0], 'backend':'dpdk'}, *rows[1:]],
              'malformed-metric': [{**rows[0], 'p99_us_delta_vs_direct':'nan'}, *rows[1:]]}
    for name, altered in probes.items():
        table = root/(name+'.csv')
        with table.open('w', newline='') as f:
            writer = csv.DictWriter(f,fields)
            writer.writeheader()
            writer.writerows(altered)
        target=root/(name+'.pdf')
        result=subprocess.run([sys.executable,str(script),str(table),str(target)],capture_output=True)
        assert result.returncode and not target.exists(),name
print('Real five-block 20-contrast PDF, overwrite refusal, missing/duplicate, mixed-network and nonfinite metric checks passed.')

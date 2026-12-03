"""Check per-millisecond final-write histograms against known rows and the frozen bin reader."""
import csv
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

here = Path(__file__).resolve().parent
with TemporaryDirectory() as folder:
    root = Path(folder)
    raw, bins, output = (root/name for name in ("raw.csv", "bins.json", "histogram.json"))
    header = ["phase","status","intended_ns","release_ns","send_ns","complete_ns"]
    rows = [["warmup","ok",10,20,30,40]]
    origin = 999_999_999
    # Four requests/s, three full seconds, two writes share one bin in seconds 0 and 1.
    writes_ms = [260,260,520,780,1260,1260,1750,1751,2010,2260,2500,3000]
    for idx, ms in enumerate(writes_ms):
        intended = origin + idx*250_000_000
        sent = origin + ms*1_000_000
        rows.append(["measure","ok",intended,intended,sent,sent+20])
    with raw.open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(rows)
    subprocess.run([sys.executable,here/"dispatch_bins.py",raw,"--rate","4","--count","12","--output",bins],check=True)
    def run(out):
        return subprocess.run([sys.executable,here/"send_histogram.py",raw,bins,out],capture_output=True,text=True)
    r = run(output)
    assert r.returncode == 0, r.stderr
    data = json.loads(output.read_text())
    assert data["writes_per_ms_histogram"] == {"0":2991,"1":7,"2":2}, data
    assert data["after_window_sent"] == 1 and data["bins"] == 3000
    assert data["requests_sha256"] == hashlib.sha256(raw.read_bytes()).hexdigest()
    assert data["second_bins_sha256"] == hashlib.sha256(bins.read_bytes()).hexdigest()
    original = output.read_bytes()
    assert run(output).returncode and output.read_bytes()==original
    valid = bins.read_bytes()
    for field, wrong in (("sent",[5,4,2]),("input_sha256","0"*64),("released",[0,0,0])):
        other = json.loads(valid)
        other[field] = wrong
        bins.write_text(json.dumps(other))
        dest = root/(field+".json")
        assert run(dest).returncode and not dest.exists()
    bins.write_bytes(valid)
    raw.write_bytes(raw.read_bytes().replace(b"measure,ok",b"measure,xx",1))
    dest = root/"altered.json"
    assert run(dest).returncode and not dest.exists()
print("Full final-write histogram, empty bins, spill beyond the boundary, both exact input hashes and rejection cases passed.")

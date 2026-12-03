"""Check plotted precision differences against each original matched block and the saved source table."""
import csv
import hashlib
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

here=Path(__file__).resolve().parent
original=here.parent/"artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-precision/analysis/paired.csv"
program=here/"plot_physical_precision.py"
assert hashlib.sha256(original.read_bytes()).hexdigest()=="9192ebc7970fe2dfdcc639bdd18daf2ce25ebb58164e90b908a9992623df11f8"
with TemporaryDirectory() as temp:
    root=Path(temp)
    os.environ["MPLCONFIGDIR"]=str(root/"mpl")
    os.environ["SOURCE_DATE_EPOCH"]="0"
    spec=importlib.util.spec_from_file_location("plotter",program)
    plot=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plot)
    data=plot.read_pairs(original)
    fig=plot.make_figure(data)
    assert len(fig.axes)==6
    fields=("guest_cpu_us_per_request_delta_vs_direct","runtime_cpu_us_per_request_delta_vs_direct","p99_us_delta_vs_direct")
    with original.open(newline="") as f:
        rows=list(csv.DictReader(f))
    assert len(rows)==20
    for index,ax in enumerate(fig.axes):
        size=(64,4096)[index//3]
        field=fields[index%3]
        points={line.get_label().lower():line for line in ax.lines}
        lo,hi=ax.get_ylim()
        for name in ("wrapper","native"):
            line=points[name]
            expected=sorted((int(r["block"]),float(r[field])) for r in rows if int(r["size"])==size and r["variant"]==name)
            assert list(line.get_ydata())==[y for _,y in expected]
            assert all(abs(float(x)-b)<0.2 for x,(b,_) in zip(line.get_xdata(),expected,strict=True))
            assert all(lo<y<hi for _,y in expected) and lo<=0<=hi
    out=root/"plot.pdf"
    def run(source,dest):
        return subprocess.run([sys.executable,program,source,dest],text=True,capture_output=True)
    result=run(original,out)
    assert result.returncode==0,result.stderr
    pdf=out.read_bytes()
    assert pdf.startswith(b"%PDF-") and len(re.findall(rb"/Type\s*/Page\b",pdf))==1
    assert run(original,out).returncode and out.read_bytes()==pdf
    for label, changed in (("missing",rows[:-1]),("duplicate",rows[:-1]+[rows[0]]),
                           ("treatment",[{**rows[0],"library_sha256":"0"*64}]+rows[1:]),
                           ("nan",[{**rows[0],fields[2]:"nan"}]+rows[1:]),
                           ("badpair",[{**rows[0],"direct_id":rows[-1]["direct_id"]}]+rows[1:])):
        bad=root/(label+".csv");dest=root/(label+".pdf")
        with bad.open("w",newline="") as f:
            w=csv.DictWriter(f,fieldnames=rows[0]);w.writeheader();w.writerows(changed)
        assert run(bad,dest).returncode and not dest.exists(),label
print("All sixty plotted values, matched block positions, full visible ranges, one page, source/treatment rejection and overwrite passed.")

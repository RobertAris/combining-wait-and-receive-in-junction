"""Validate descriptive D33 joint counts on verified precision inputs, exact ties and incomplete blocks."""
import csv
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

here=Path(__file__).resolve().parent
pair=here.parent/"artifacts/cloudlab-2026-12-01/pair-329924"
source=pair/"studies/qs-precision"
paths=("study.json","analysis/runs.csv","analysis/paired.csv")
with tempfile.TemporaryDirectory() as td:
    t=Path(td)
    study=t/"precision";(study/"analysis").mkdir(parents=True)
    for key in paths:
        (study/key).write_bytes((source/key).read_bytes())
    def go(name):
        out=t/(name+".json")
        res=subprocess.run([sys.executable,here/"joint_cpu_latency.py",study,out],text=True,capture_output=True)
        return out,res
    def load(rel):
        with (study/rel).open(newline="") as f:return list(csv.DictReader(f))
    def write(rel,rows):
        with (study/rel).open("w",newline="") as f:
            w=csv.DictWriter(f,fieldnames=rows[0].keys());w.writeheader();w.writerows(rows)
    out,res=go("result");assert res.returncode==0,res.stderr
    data=json.loads(out.read_text())
    assert data["input_sha256"]=={k:hashlib.sha256((study/k).read_bytes()).hexdigest() for k in paths}
    assert data["planned_settings"]==data["complete_settings"]==2
    cases=sorted(data["settings"],key=lambda x:x["size"])
    counts={"native-direct":{"guest":[3,5],"runtime":[3,5]},"native-wrapper":{"guest":[4,3],"runtime":[3,3]}}
    for contrast,scopes in counts.items():
        for scope,expected in scopes.items():
            summary=data["summary"][contrast][scope]
            assert summary["joint_medians"]==2 and summary["all_five_joint"]==expected.count(5)
            assert summary["sign_table"]["lower"]["lower"]==2
            assert sum(sum(row.values()) for row in summary["sign_table"].values())==2
            for s,n in zip(cases,expected,strict=True):
                result=s["contrasts"][contrast][scope]
                assert result["joint_blocks"]==n and len(result["cpu_deltas"])==len(result["p99_deltas"])==5
    saved=out.read_bytes()
    assert go("result")[1].returncode and out.read_bytes()==saved
    runs,pairs=load(paths[1]),load(paths[2])
    for r in runs:
        for f in ("runtime_cpu_us_per_request","guest_cpu_us_per_request","p99_us"):
            r[f]="1.25"
    for r in pairs:
        for f in ("runtime_cpu_us_per_request","guest_cpu_us_per_request","p99_us"):
            r[f+"_delta_vs_direct"]="0"
    write(paths[1],runs);write(paths[2],pairs)
    out,res=go("ties");assert res.returncode==0,res.stderr
    tdoc=json.loads(out.read_text())
    for scopes in tdoc["summary"].values():
        for s in scopes.values():
            assert s["sign_table"]["equal"]["equal"]==2 and s["all_five_joint"]==s["joint_medians"]==0
    absent=next(r for r in runs if r["block"]=="2" and r["size"]=="64" and r["variant"]=="native")
    absent["valid"]="False";absent["reason"]="synthetic missing endpoint"
    write(paths[1],runs);write(paths[2],[r for r in pairs if not (r["block"]=="2" and r["size"]=="64")])
    out,res=go("partial");assert res.returncode==0,res.stderr
    part=json.loads(out.read_text());assert part["planned_settings"]==2 and part["complete_settings"]==1
    short=next(s for s in part["settings"] if s["size"]==64)
    assert short["blocks"]==[1,3,4,5]
    for scopes in part["summary"].values():
        for s in scopes.values():assert s["sign_table"]["equal"]["equal"]==1
print("Independent precision joint counts, both contrasts, both CPU scopes, exact ties, partial triplets and overwrite passed.")

"""Verify causal witness arithmetic and a real local three-step clock exchange."""
import csv
import json
from pathlib import Path
import subprocess
import sys
import tempfile


def put(path,value):
    path.write_text(json.dumps(value)+"\n")


if __name__=="__main__":
    program=Path(__file__).with_name("profile_witness.py")
    with tempfile.TemporaryDirectory() as tmp:
        p=Path(tmp)
        c=p/"live"
        subprocess.run([sys.executable,str(program),"collect","--local","--seconds","1",
                        "--period-ms","100","--output",str(c)],check=True,timeout=8)
        lines=[json.loads(line) for line in (c/"witness.jsonl").read_text().splitlines()]
        assert len(lines)>=3 and all(v["client_before_ns"]<=v["server_ns"]<=v["client_after_ns"] for v in lines)
        assert json.loads((c/"status.json").read_text())["complete"]
        case=p/"case"; (case/"client").mkdir(parents=True)
        put(case/"execution.json",dict(complete=True,server_exit=0,client_exit=0))
        put(case/"case.json",dict(size=64,registered=2,active=1,warmup=1,count=3,rate=100))
        put(case/"client/summary.json",dict(complete=True,errors=[],config=dict(rate=100.0,size=64,registered=2,active=1,warmup=1,count=3),
                                           phases={"measure":{"requested":3,"validated":3},"warmup":{"requested":1,"validated":1}}))
        with (case/"client/requests.csv").open("w",newline="") as f:
            w=csv.writer(f);w.writerow(["index","phase","connection","intended_ns","send_ns","complete_ns","status"])
            for index,start in enumerate((1_000_000,11_000_000,21_000_000,31_000_000)):
                w.writerow([index,"warmup" if not index else "measure",0,start,start+1,start+20,"ok"])
        rows=[
            (1,10_000_000,10,10_010_000),(2,11_000_020,20,11_010_020),
            (3,12_000_000,30,12_010_000),(4,25_000_000,40,25_010_000),
            (5,30_990_000,50,31_000_000),(6,32_000_000,60,32_010_000)]
        # Independent server clock origin; comparing absolute client time to server time is invalid.
        fields=("seq","client_before_ns","server_ns","client_after_ns")
        c=p/"synthetic"
        c.mkdir()
        put(c/"status.json",{"complete":True,"count":len(rows),"mode":"fixture"})
        put(c/"metadata.json",{"clock":"CLOCK_MONOTONIC","mode":"fixture",
                               "client":{"hostname":"test-client"},"server":{"hostname":"test-server"}})
        (c/"witness.jsonl").write_text("".join(json.dumps(dict(zip(fields,r)))+"\n" for r in rows))
        path=p/"window.json"
        argv=[sys.executable,str(program),"cut","--collection",str(c),"--case",str(case),"--output",str(path)]
        subprocess.run(argv,check=True)
        window=json.loads(path.read_text())
        assert window["lo_ns"]==30 and window["hi_ns"]==40,window
        assert window["first_complete_ns"]==11_000_020 and window["last_intended_ns"]==31_000_000
        assert subprocess.run(argv,capture_output=True).returncode!=0
        d=json.loads((case/"client/summary.json").read_text());d["complete"]=False;put(case/"client/summary.json",d)
        argv[-1]=str(p/"invalid.json")
        assert subprocess.run(argv,capture_output=True).returncode!=0
    print("Causal window with independent clock origins, strict boundaries, local exchange and invalid cases passed.")

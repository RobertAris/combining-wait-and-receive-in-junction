"""Check release-time metrics, producer status contradictions and compatible pairing."""
import csv
import importlib.util
import json
from pathlib import Path
import sys
import tempfile

from check_analysis import populate


def module(path):
    spec=importlib.util.spec_from_file_location("candidate_analysis",path)
    mod=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def put(path, data):
    path.write_text(json.dumps(data)+"\n")


def main():
    analyzer=module(Path(__file__).with_name("analyze.py"))
    with tempfile.TemporaryDirectory() as tmp:
        p=Path(tmp)
        populate(p)
        study=json.loads((p/"study.json").read_text())
        meta={k:study[k] for k in ("backend","purpose","seed")}
        meta["analysis_scope"]="development"
        cases=study["cases"][:3]
        rows=[]
        for case in cases:
            root=p/"runs"/case["id"]/"client"
            summary=root/"summary.json"
            data=json.loads(summary.read_text())
            data.update(status_counts={"ok":100})
            data["config"].update(pacing="spin",rate=100.0)
            data["phases"]["measure"].update(elapsed_ns=2_000_000_000,thread_cpu_ns=1_000_000_000,
                                             max_outstanding_per_connection=3,status_counts={"ok":100})
            data["phases"]["warmup"].update(elapsed_ns=0,thread_cpu_ns=0,max_outstanding_per_connection=0,
                                            status_counts={})
            put(summary,data)
            with (root/"requests.csv").open() as f: raw=list(csv.DictReader(f))
            for line in raw: line["release_ns"]=str(int(line["intended_ns"])+500)
            with (root/"requests.csv").open("w",newline="") as f:
                w=csv.DictWriter(f,fieldnames=list(raw[0])); w.writeheader(); w.writerows(raw)
            row=analyzer.Trial(p,meta,case).analyze()
            assert row["valid"],row["reason"]
            for field,want in (("release_lag_p999_us",.5),("p99_from_release_us",98.5),
                               ("p99_shift_us",.5),("p99_from_send_us",98),
                               ("client_thread_cpu_fraction",.5),("client_max_outstanding",3),
                               ("achieved_rps",50)):
                assert abs(row[field]-want)<1e-8,(field,row[field],want)
            rows.append(row)
        # A different client method in one variant must not form a triplet.
        data["config"]["pacing"]="selector"
        put(summary,data)
        rows[-1]=analyzer.Trial(p,meta,cases[-1]).analyze()
        _,pairs=analyzer.paired_results(rows,meta)
        assert not pairs
        for scope,bad in (("top",{"timeout":1}),("teardown",{"idle_eof":1}),
                          ("measure",{"ok":99,"timeout":1})):
            altered=json.loads(json.dumps(data))
            report=altered if scope=="top" else altered["phases"].setdefault(scope,{})
            report["status_counts"]=bad
            put(summary,altered)
            row=analyzer.Trial(p,meta,cases[-1]).analyze()
            assert not row["valid"] and not row.get("p99_us") and next(iter(bad)) in row["client_diagnostics"]
    print("Pacing metrics, achieved rate, contradictory status counts and mixed-mode pairing checks passed.")


if __name__=="__main__":
    main()

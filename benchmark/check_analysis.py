"""Offline acceptance fixture with known percentiles, CPU units and one failed block."""

import csv
import json
from pathlib import Path
import subprocess
import sys
import tempfile


def save(path, value):
    path.write_text(json.dumps(value) + "\n")


def populate(study):
    cases = []
    for block in (1, 2):
        for variant in ("direct", "wrapper", "native"):
            case = dict(id=f"b{block}-{variant}", variant=variant, block=block, size=64,
                        active=2, registered=8, rate=100, warmup=0, count=100)
            cases.append(case)
            where = study / "runs" / case["id"]
            client, server = where / "client", where / "server"
            client.mkdir(parents=True)
            server.mkdir()
            save(where / "case.json", case)
            save(where / "execution.json", {"complete":True, "server_exit":0, "client_exit":0})
            config = {key:case[key] for key in ("size","active","registered","rate","warmup","count")}
            ok = block == 1 or variant != "wrapper"
            save(client / "summary.json", dict(complete=ok, config=config, errors=[] if ok else ["idle EOF"],
                  phases={"measure":dict(requested=100, validated=100, sent=100, elapsed_ns=1_000_000_000),
                          "warmup":dict(requested=0, validated=0, sent=0)}))
            (server / "server.log").write_text("MEASURE_START\nMEASURE_END\n" + json.dumps(
                dict(mode=variant, size=64, registered=8, measured_completed=100, warmup_completed=0,
                     cpu_start_ns=50_000, cpu_end_ns=450_000, errors=0)) + "\n")
            save(server / "host.json", dict(complete=True, runtime_cpu_ns=800_000,
                                           iokernel_cpu_ns=100_000_000))
            fields = "index phase connection intended_ns send_ns complete_ns send_lag_ns latency_ns bytes_sent status".split()
            with (client / "requests.csv").open("w", newline="") as file:
                writer = csv.writer(file)
                writer.writerow(fields)
                for i in range(100):
                    target = 1_000_000_000 + i*10_000_000
                    latency = (i+1)*1000
                    writer.writerow([i,"measure",i%2,target,target+1000,target+latency,1000,latency,64,"ok"])
    save(study / "study.json", dict(schema_version=1,purpose="development",backend="tap",seed=7,cases=cases))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        study = Path(tmp) / "input"
        populate(study)
        output = Path(tmp) / "analysis"
        argv = [sys.executable, str(Path(__file__).with_name("analyze.py")), str(study),
                "--output", str(output)]
        subprocess.run(argv, check=True)
        with (output / "runs.csv").open() as file:
            rows = {r["id"]:r for r in csv.DictReader(file)}
        assert len(rows) == 6
        row = rows["b1-direct"]
        assert row["valid"].lower() == "true"
        for key, value in [("p99_us",99),("send_lag_p99_us",1),("achieved_rps",100),
                           ("guest_cpu_us_per_request",4),("runtime_cpu_us_per_request",8),
                           ("iokernel_cpu_us_per_request",1000)]:
            assert abs(float(row[key]) - value) < 1e-9, (key, row[key])
        assert rows["b2-wrapper"]["valid"].lower() == "false"
        assert rows["b2-wrapper"]["reason"]
        assert rows["b2-wrapper"]["p99_us"] == ""
        with (output / "paired.csv").open() as file:
            paired = list(csv.DictReader(file))
        assert paired and all(int(r["block"]) == 1 for r in paired)
        for filename in ("p99.png","cpu.png","iokernel_cpu.png"):
            assert (output / filename).read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
        assert subprocess.run(argv, capture_output=True).returncode != 0
    print("Raw percentiles, three CPU scopes, throughput, invalid-trial retention and paired figures passed.")

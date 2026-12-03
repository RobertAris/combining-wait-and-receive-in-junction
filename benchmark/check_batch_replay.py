"""Check offline reproduction of the application-visible batch counters."""
import csv
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile


def write_json(path, value):
    path.write_text(json.dumps(value) + "\n")


script = Path(__file__).with_name("replay_batches.py")
with tempfile.TemporaryDirectory() as temp:
    study = Path(temp) / "study"
    study.mkdir()
    cases = []
    results = []
    for variant in ("direct", "wrapper", "native"):
        ident = f"b1-r64-a8-s64-q1000-{variant}"
        case = dict(id=ident, block=1, variant=variant, registered=64, active=8,
                    size=64, rate=1000, warmup=1, count=2)
        cases.append(case)
        results.append({**case, "valid": "True", "reason": ""})
        directory = study / "runs" / ident
        (directory / "server").mkdir(parents=True)
        write_json(directory / "case.json", case)
        counts = dict(scope="whole_echo_loop", wait_calls=3, wait_eintr=1,
                      wait_other_errors=0, explicit_recv_calls=0 if variant == "native" else 3,
                      explicit_recv_eagain=0, explicit_recv_eintr=0, data_records=3,
                      zero_records=0, error_records=0, bytes=192, return_hist=[0, 1, 1] + [0]*6)
        data = ("BATCH_ACTIVITY " + json.dumps(counts) + "\n").encode()
        (directory / "server/server.log").write_bytes(data)
        artifact = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        write_json(directory / "execution.json", {"complete": True, "plan": {"id": ident},
                   "artifacts": {"server/server.log": artifact}})
    write_json(study / "study.json", {"cases": cases})
    runs = study / "runs.csv"

    def write_runs(rows):
        with runs.open("w", newline="") as out:
            writer = csv.DictWriter(out, fieldnames=results[0])
            writer.writeheader()
            writer.writerows(rows)

    def invoke(name):
        output = Path(temp) / name
        process = subprocess.run([sys.executable, str(script), str(study), str(runs), str(output)],
                                 capture_output=True, text=True)
        return output, process

    write_runs(results)
    output, proc = invoke("replay.csv")
    assert proc.returncode == 0, proc.stderr
    original = output.read_bytes()
    with output.open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert [row["variant"] for row in rows] == ["direct", "wrapper", "native"]
    assert [float(row["application_wait_and_recv_calls_per_echo"]) for row in rows] == [2, 2, 1]
    assert all(float(r["multiple_item_fraction"]) == .5 and float(r["mean_items"]) == 1.5
               and int(r["echoes"]) == 3 for r in rows)
    assert invoke("replay.csv")[1].returncode and output.read_bytes() == original
    for bad in [results[:-1], [results[1], results[1], results[2]],
                [{**results[0], "valid": "False"}, *results[1:]],
                [{**results[0], "warmup": 2}, *results[1:]]]:
        write_runs(bad)
        path, rejected = invoke("bad.csv")
        assert rejected.returncode and not path.exists()
    write_runs(results)
    log = study / "runs" / cases[-1]["id"] / "server/server.log"
    log.write_bytes(log.read_bytes() + b"changed\n")
    path, rejected = invoke("bad.csv")
    assert rejected.returncode and not path.exists()
print("Replayed three variants, histogram and per-echo rates; rejected stale inputs and overwrite.")

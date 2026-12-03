"""Check the two observed host processes against independently audited precision ticks."""
import csv
from pathlib import Path
import json
import shutil
import subprocess
import sys
import tempfile

source = Path(sys.argv[1])
script = Path(__file__).with_name("process_cpu.py")
with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    study = tmp / source.name
    files = [source / "study.json", source / "analysis/runs.csv", source / "analysis/paired.csv"]
    schedule = json.loads((source / "study.json").read_text())
    for case in schedule["cases"]:
        root = source / "runs" / case["id"]
        files.extend([root / "execution.json", root / "server/host.json"])
    for path in files:
        dest = study / path.relative_to(source)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dest)

    def run(name):
        output = tmp / name
        result = subprocess.run([sys.executable, str(script), str(study), str(output)],
                                capture_output=True, text=True)
        return output, result

    output, result = run("result.json")
    assert result.returncode == 0, result.stderr
    initial = output.read_bytes()
    data = json.loads(initial)
    expected = {64: [1, 0, -3, -2, -1], 4096: [-2, -13, -21, -8, -6]}
    assert data["complete_settings"] == data["planned_settings"] == 2
    for row in data["settings"]:
        size = row["size"]
        nd = row["contrasts"]["native-direct"]
        assert row["blocks"] == [1, 2, 3, 4, 5] and nd["ticks"] == expected[size]
        divisor = 301000 if size == 64 else 1032000
        assert abs(nd["median_us_per_echo"] - sorted(expected[size])[2] * 10000 / divisor) < 1e-12
        assert set(row["contrasts"]) == {"native-direct", "wrapper-direct", "native-wrapper"}
        for a, b, c in zip(nd["ticks"], row["contrasts"]["wrapper-direct"]["ticks"],
                           row["contrasts"]["native-wrapper"]["ticks"]):
            assert a - b == c
    assert data["signs"]["native-direct"] == {"lower": 2, "equal": 0, "higher": 0}
    assert run("result.json")[1].returncode and output.read_bytes() == initial
    host = study / "runs" / schedule["cases"][0]["id"] / "server/host.json"
    original = host.read_bytes()
    host.write_bytes(original + b" ")
    bad, result = run("bad.json")
    assert result.returncode and not bad.exists()
    host.write_bytes(original)
    table = study / "analysis/runs.csv"
    with table.open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    rows[0]["csv_measure_validated"] = "1"
    with table.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    bad, result = run("bad.json")
    assert result.returncode and not bad.exists()
print("Matched independently audited precision ticks and all three paired identities; rejected altered input and overwrite.")

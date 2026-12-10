"""Render the wait_recv paper from the published trial tables and analysis results."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
ECHO = Path("artifacts/echo-saturation-330544")
OLD = Path("artifacts/cloudlab-2026-12-01/pair-329924/studies")
NEW = Path("artifacts/cloudlab-2026-12-06")
SINGLE = NEW / "allocation-330544/analysis"
ENDING = NEW / "ending-330544/analysis"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="new or empty output directory")
    parser.add_argument("--wait-recv-only", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    out = args.destination.resolve()
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        parser.error("the output directory must be empty")

    commands = [
        ("report/final/plot_joint.py", OLD / "qs-grid", out / "joint-grid.pdf"),
        (ECHO / "inputs/endpoint_plot.py", ECHO / "results/trials.csv", out / "echo-capacity.pdf",
         "--sixteen-ledger", ECHO / "results/supplement-16-trials.csv"),
        ("report/dec06/cache_figure.py", SINGLE / "figure-points.json", out / "cache-allocation.pdf"),
        ("report/dec06/cache_delivery_figure.py", NEW / "dual-clock-330544/analysis/completion-windows.json",
         out / "cache-two-senders.pdf"),
        ("report/dec06/ending_figure.py", ENDING / "ending-results.json", ENDING / "service-bracket.json",
         out / "cache-ending.pdf"),
        ("report/plot_precision_periods.py", OLD / "qs-precision/analysis/paired.csv", OLD / "qs-precision-repeat",
         out / "qs-precision-repeat-periods.pdf"),
        ("report/dec06/cache_profile_table.py", SINGLE / "diagnostics.json", out / "cache-profile-table.tex"),
    ]
    for command in commands:
        subprocess.run([sys.executable, "-B", *map(str, command)], cwd=ROOT, check=True)
    outputs = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in sorted(out.iterdir())}
    (out / "output-sha256.json").write_text(json.dumps(outputs, indent=2) + "\n")
    expected = json.loads((ROOT / "papers/figure-sha256.json").read_bytes())
    differences = [name for name in expected if outputs.get(name) != expected[name]]
    if differences:
        print("Published byte hashes differ for: " + ", ".join(differences), file=sys.stderr)
        print("Compare fonts, rendering environment and numerical inputs.", file=sys.stderr)
    else:
        print("All six plots and the profile table match the published SHA-256 digests.")


if __name__ == "__main__":
    main()

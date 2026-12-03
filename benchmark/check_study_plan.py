"""Independent CLI checks for the frozen paired experiment order."""
import collections
import json
from pathlib import Path
import subprocess
import sys
import tempfile


def run(out, extra=(), expect=0):
    argv = [sys.executable, str(Path(__file__).with_name("plan_study.py")),
            "--output", str(out), "--purpose", "development", "--backend", "tap",
            "--registered", "8", "--registered", "64", "--active", "8",
            "--rate64", "100", "--rate64", "200", "--rate4096", "75",
            "--reps", "5", "--warmup-seconds", "2", "--measure-seconds", "3",
            "--seed", "101", *extra]
    result = subprocess.run(argv, capture_output=True, text=True)
    assert (result.returncode == 0) == (expect == 0), (argv, result.stderr)
    if expect == 0:
        return json.loads((out / "study.json").read_text())


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        plan = run(root / "first")
        again = run(root / "second")
        assert plan["cases"] == again["cases"] and plan["seed"] == 101
        assert (plan["purpose"], plan["backend"], plan["schema_version"]) == ("development", "tap", 1)
        cases = plan["cases"]
        assert len(cases) == 90 and len({c["id"] for c in cases}) == 90
        assert [c["block"] for c in cases] == sorted(c["block"] for c in cases)
        for i in range(0, len(cases), 3):
            trio = cases[i:i + 3]
            assert {c["variant"] for c in trio} == {"direct", "wrapper", "native"}
            assert len({(c["block"], c["registered"], c["active"], c["size"], c["rate"])
                        for c in trio}) == 1
        expected = collections.Counter((b, r, s, q, v)
            for b in range(1, 6) for r in (8, 64)
            for s, q in [(64, 100), (64, 200), (4096, 75)]
            for v in ("direct", "wrapper", "native"))
        assert collections.Counter((c["block"], c["registered"], c["size"], c["rate"], c["variant"])
                                   for c in cases) == expected
        assert all(c["active"] == 8 and c["warmup"] == 2*c["rate"]
                   and c["count"] == 3*c["rate"] for c in cases)
        run(root / "first", expect=1)
        assert run(root / "seed", ["--seed", "102"])["cases"] != cases
        run(root / "bad", ["--purpose", "performance"], expect=1)
        run(root / "bad2", ["--active", "20"], expect=1)
    print("Paired cells, request counts, seeded order, provenance and refusal paths passed.")

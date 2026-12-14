"""Rebuild the paper's load curves and its matched foreground transmit profiles."""
from collections import Counter, defaultdict
import hashlib
from pathlib import Path
from statistics import median
import shutil
import sys
from tempfile import TemporaryDirectory

import figures
import flames
from profile_data import PERIOD, prepare_elf
from replay_case import STUDY, read, replay
from transmit_flame import render


def available_id(name):
    base = STUDY / "runs" / name
    matches = [p for p in [base, *base.parent.glob(base.name + "-try*")] if (p / "complete.json").exists()]
    assert len(matches) == 1, name
    return matches[0].name

def replay_profiles(out):
    schedule = [r for r in read(STUDY / "profile-schedule.json")
                if r["rate"] == 850000 and r["arm"] in ("ordinary", "native")]
    assert len(schedule) == 6
    reports = defaultdict(list)
    folded = defaultdict(Counter)
    with TemporaryDirectory() as temp:
        elfs = prepare_elf(Path(temp))
        for wanted in schedule:
            ident = available_id(wanted["id"])
            print(ident, flush=True)
            case = replay(STUDY, ident)
            saved = case["arguments"]
            assert (saved["arm"], saved["profile"], saved["plan"], case["workload"]["rate"]) == (
                wanted["arm"], "dwarf", wanted["plan"], wanted["rate"])
            report, stacks = flames.replay_capture(case, elfs, out)
            arm = wanted["arm"]
            reports[arm].append(report)
            folded[arm].update(stacks)
    for arm, counter in folded.items():
        name = f"{arm}-850000"
        flames.render(counter, out / (name + ".svg"),
                      f"{arm.capitalize()} Memcached at 850,000 offered ops/s")
        assert (out / (name + ".folded")).read_bytes() == (STUDY / "analysis/flames" / (name + ".folded")).read_bytes()
        assert (out / (name + ".svg")).read_bytes() == (STUDY / "analysis/flames" / (name + ".svg")).read_bytes()
        entries = reports[arm]
        user = sum(r["window_modes"]["U"] for r in entries)
        transmit = sum(r["inclusive_families"].get("Memcached transmit", 0) for r in entries)
        lock = sum(r["mutex_lock_callers"].get("memcached!transmit", 0) for r in entries)
        def cycles(r, n):
            lo, hi = r["covered_reply_bounds"]
            return (n * PERIOD / hi + n * PERIOD / lo) / 2
        print(arm, "samples", user, "transmit", transmit, "lock", lock,
              "total cycles/reply", median(cycles(r, r["window_modes"]["U"]) for r in entries),
              "readiness cycles/reply", median(cycles(r, r["categories"].get("readiness", 0)) for r in entries))
    # Point the unmodified Figure 3 renderer at both reinstated folds in the isolated checkout.
    for arm in folded:
        name = f"{arm}-850000.folded"
        shutil.copyfile(out / name, STUDY / "analysis/flames" / name)
    render(out)
    for ext in ("pdf", "svg"):
        result = out / f"memcached-transmit-stacks.{ext}"
        assert result.read_bytes() == (STUDY / "figures" / result.name).read_bytes()
        print(result.name, hashlib.sha256(result.read_bytes()).hexdigest())

if __name__ == "__main__":
    destination = Path(sys.argv[1]).resolve()
    for fmt in ("pdf", "svg"):
        figures.render(STUDY / "analysis/held-runs.csv", destination / f"memcached-load-curves.{fmt}")
    replay_profiles(destination)

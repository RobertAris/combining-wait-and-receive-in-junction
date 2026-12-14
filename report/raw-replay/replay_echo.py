"""Rebuild paper Figure 1 from its 32 sealed captures and the public plan."""
import argparse
from pathlib import Path
import sys

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("study", type=Path)
parser.add_argument("scorer", type=Path, help="compiled ops/score_rows.cc")
parser.add_argument("output", type=Path)
args = parser.parse_args()
study, scorer, output = (p.resolve() for p in (args.study, args.scorer, args.output))
sys.path.insert(0, str(study / "ops"))

from decode_sender import read, sha
from paired_effects import evaluate, freeze_echo
from plot_primary import load_analysis, render, write_plots
from replay_capture import replay

plan_path = study / "release/physical-plan.json"
published = study / "analysis/final"
held = read(plan_path)["assignments"]["held"]
reference, offers = load_analysis(plan_path, published)
locked_path = published / "lock/primary-scores.json"
lock = read(published / "lock/scores-lock.json")
assert lock["source_sha256"] == sha(study / "ops/lock_scores.py")
published_scores = read(locked_path)
joined = published_scores.copy()
selected = {
    (row["block"], row["size"], row["arm"]): row
    for row in held
    if row["load"] == "near" and row["shape"] == "across32" and row["arm"] in ("direct", "native")
}
assert selected.keys() == {
    (block, size, arm) for block in range(1, 9)
    for size in (64, 4096) for arm in ("direct", "native")
}

raw_results = []
for row in sorted(selected.values(), key=lambda row: row["order"]):
    case = study / "runs" / row["case"]
    assert not list(case.parent.glob(case.name + "-try*"))
    record = replay(study, case, plan_path, scorer)
    evidence = lock["evidence"][row["score_id"]]
    assert record["score_id"] == row["score_id"]
    assert record["assignment_sha256"] == lock["release_sha256"]
    assert record["case_source_sha256"] == evidence["launch_sha256"]
    assert sha(case / "complete.json") == evidence["seal_sha256"]
    assert {role: item["sha256"] for role, item in record["archives"].items()} == evidence["inputs_sha256"]
    measured, application = record["sender"]["phases"]["measure"], record["application"]
    assert record["occupancy"] is None and all(record["exits"][role] == 0 for role in ("client", "server"))
    assert record["sender"]["complete"] and record["sender"]["control_complete"] and measured["started"]
    assert evidence["loop_available"] and application["loop_cpu_ns"] > 0
    assert measured["scheduled"] == measured["validated"] == application["denominator"] == row["count"]
    assert measured["wall_replies"] == evidence["validated_wall"]
    assert measured["validated"] == evidence["validated_drain"]
    joined[row["score_id"]] = {"loop_ns": application["loop_cpu_ns"], "verified": measured["validated"]}
    raw_results.append({
        "case": row["case"], "score_id": row["score_id"], "block": row["block"], "size": row["size"],
        "arm": row["arm"], "rate": row["rate"], "loop_ns": application["loop_cpu_ns"],
        "verified_by_drain": measured["validated"], "verified_before_cutoff": measured["wall_replies"],
    })
    print(f"Replayed {len(raw_results):2}/32 {row['case']}", flush=True)

assert len(held) == len(joined) == 332
assert freeze_echo.encoding(joined) == locked_path.read_bytes()
calculated = evaluate(held, joined)
assert freeze_echo.encoding(calculated) == freeze_echo.encoding(reference)
write_plots(output, plan_path, published, render(calculated, offers))
for filename in ("primary-loop-savings.pdf", "primary-loop-savings.svg"):
    assert (output / filename).read_bytes() == (published / "figures" / filename).read_bytes()
    print(f"{sha(output / filename)}  {filename}")

with (output / "raw-replay.json").open("xb") as file:
    file.write(freeze_echo.encoding({
        "raw_trial_count": len(raw_results),
        "other_authentic_scores_used_for_structure": len(held) - len(raw_results),
        "frozen_plan_sha256": sha(plan_path),
        "public_score_table_sha256": sha(locked_path),
        "cpp_scorer_source_sha256": sha(study / "ops/score_rows.cc"),
        "raw_trials": raw_results, "by_payload": calculated,
    }))

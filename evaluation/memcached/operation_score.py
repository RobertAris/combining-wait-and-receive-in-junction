"""Describe GET and SET populations in a validated Memcached run."""

import json
from pathlib import Path

import numpy as np

from score import DURATION_NS, NS, PLAN, PLAN_HEADER, RESULT, RESULT_HEADER, WARMUP, _percentiles


def by_operation(plan_dir, client_dir):
    """Return operation counts and latency ranks for inputs validated by score().

    Wall counts include replies to warmup arrivals. Cohort counts and ranks
    use arrivals due during measurement, including validated drain replies.
    """
    plan_dir, client_dir = Path(plan_dir), Path(client_dir)
    group = json.loads((client_dir / "group.json").read_text(encoding="utf-8"))
    start = group["start_ns"]
    warmup_ns = WARMUP * NS
    begin, end = start + warmup_ns, start + DURATION_NS
    operations = ("GET", "SET")
    scores = {
        name: dict(offered=0, wall_replies=0, by_end=0, drain=0, timeout=0, errors=0)
        for name in operations
    }
    samples = {name: [] for name in operations}

    for entry in group["shards"]:
        shard = entry["shard"]
        # Within each shard the result file follows plan row order.
        plan = np.fromfile(plan_dir / f"shard-{shard}.bin", dtype=PLAN, offset=PLAN_HEADER.size)
        result = np.fromfile(client_dir / f"result-{shard}.bin", dtype=RESULT, offset=RESULT_HEADER.size)
        due, reply, status = plan["due"], result["reply"], result["status"]
        cohort = (due >= warmup_ns) & (due < DURATION_NS)
        valid = cohort & (status == 0)
        masks = {
            "offered": cohort,
            "wall_replies": (reply >= begin) & (reply < end),
            "by_end": valid & (reply < end),
            "drain": valid & (reply >= end),
            "timeout": cohort & (status == 1),
            "errors": cohort & (status == 2),
        }
        for code, name in enumerate(operations):
            matches = plan["op"] == code
            totals = scores[name]
            for field, mask in masks.items():
                totals[field] += int(np.count_nonzero(matches & mask))
            completed = matches & valid
            samples[name].append(reply[completed] - (due[completed] + np.uint64(start)))

    for name, totals in scores.items():
        primary, conditional = _percentiles(samples[name], totals["offered"])
        totals.update(
            p50_us=primary["p50"], p99_us=primary["p99"],
            conditional_p50_us=conditional["p50"], conditional_p99_us=conditional["p99"],
        )
    return scores

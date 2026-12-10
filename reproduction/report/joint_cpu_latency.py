#!/usr/bin/env python3
"""Tally joint paired CPU and intended-arrival p99 directions by workload."""

import argparse
import csv
import hashlib
import json
from pathlib import Path
from statistics import median

import compare_wrapper


CPU_METRICS = {"runtime": "runtime_cpu_us_per_request", "guest": "guest_cpu_us_per_request"}
P99 = "p99_us"
METRICS = (*CPU_METRICS.values(), P99)
CONTRASTS = ("native-direct", "native-wrapper")
SIGNS = ("lower", "equal", "higher")


def direct_deltas(blocks, scheduled, runs):
    deltas = {metric: [] for metric in METRICS}
    for block in blocks:
        trials = scheduled[block]
        native = compare_wrapper.run_metrics(runs[trials["native"]])
        direct = compare_wrapper.run_metrics(runs[trials["direct"]])
        for metric in METRICS:
            deltas[metric].append(native[metric] - direct[metric])
    return deltas


def sign(delta):
    if delta < 0:
        return "lower"
    return "higher" if delta > 0 else "equal"


def joint(cpu, p99):
    return cpu < 0 and p99 <= 0


def summarize(settings, runs, linked):
    # Use the canonical comparison's accepted triplets for both contrasts.
    matched = compare_wrapper.summarize(settings, runs, linked)
    summary = {
        contrast: {
            scope: dict(sign_table={row: dict.fromkeys(SIGNS, 0) for row in SIGNS},
                        joint_medians=0, all_five_joint=0)
            for scope in CPU_METRICS
        }
        for contrast in CONTRASTS
    }
    workloads = []
    for setting in matched["settings"]:
        blocks = setting["blocks"]
        scheduled = settings[compare_wrapper.setting_key(setting)]
        deltas = {
            "native-direct": direct_deltas(blocks, scheduled, runs),
            "native-wrapper": {
                metric: setting["metrics"][metric]["block_deltas"] for metric in METRICS
            },
        }
        contrasts = {}
        for contrast, metrics in deltas.items():
            p99 = metrics[P99]
            median_p99 = median(p99) if blocks else None
            scopes = {}
            for scope, metric in CPU_METRICS.items():
                cpu = metrics[metric]
                median_cpu = median(cpu) if blocks else None
                joint_blocks = sum(joint(c, p) for c, p in zip(cpu, p99, strict=True))
                scopes[scope] = dict(cpu_deltas=cpu, p99_deltas=p99, median_cpu=median_cpu,
                                     median_p99=median_p99, joint_blocks=joint_blocks)
                if len(blocks) == len(compare_wrapper.BLOCKS):
                    tally = summary[contrast][scope]
                    tally["sign_table"][sign(median_cpu)][sign(median_p99)] += 1
                    tally["joint_medians"] += joint(median_cpu, median_p99)
                    tally["all_five_joint"] += joint_blocks == len(compare_wrapper.BLOCKS)
            contrasts[contrast] = scopes
        workload = {field: setting[field] for field in compare_wrapper.CONDITION}
        workloads.append(dict(workload, blocks=blocks, contrasts=contrasts))
    return dict(planned_settings=matched["planned_settings"],
                complete_settings=matched["complete_settings"], settings=workloads, summary=summary)


def analyze(study):
    schedule, runs_csv, pairs = compare_wrapper.SCHEDULE, compare_wrapper.RUNS, compare_wrapper.PAIRS
    inputs = {name: (study / name).read_bytes() for name in (schedule, runs_csv, pairs)}
    cases, settings, study_context = compare_wrapper.read_schedule(inputs[schedule])
    runs = compare_wrapper.read_runs(inputs[runs_csv], cases, study_context)
    linked = compare_wrapper.read_links(inputs[pairs], cases, settings, runs, study_context)
    result = summarize(settings, runs, linked)
    result["input_sha256"] = {name: hashlib.sha256(data).hexdigest() for name, data in inputs.items()}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("study", type=Path, help="directory with study.json and canonical analysis tables")
    parser.add_argument("output", type=Path, help="new JSON summary file")
    args = parser.parse_args()
    try:
        content = json.dumps(analyze(args.study), indent=2, allow_nan=False) + "\n"
        compare_wrapper.write_output(args.output, content.encode("utf-8"))
    except (OSError, ValueError, csv.Error, RecursionError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()

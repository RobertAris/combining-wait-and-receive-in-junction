#!/usr/bin/env python3
"""Summarize the D36 six-block precision repeat from canonical study tables."""

import argparse
import csv
from decimal import Decimal
import hashlib
import json
import math
from pathlib import Path
from statistics import median
import sys
from types import SimpleNamespace

from compare_wrapper import (
    CASE_FIELDS, METRICS as BASE_METRICS, PAIRS, RUNS, SCHEDULE, STUDY_FIELDS,
    TRIAL_COUNTS, csv_rows, matching_case, setting_key, unique_object, write_output,
)

# The physical study is frozen using this sibling planner.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "benchmark"))
from plan_study import build_study


LIBRARY = "client-library.json"
D25_SHA256 = "9a8e609313ecf2ec04c1f6d8e844c23ecf8231f8ba82384699c44dbd4bc05ac3"
TREATMENT = {
    "generator": "c-poll-v1", "pacing": "spin",
    "instrumentation": "release_ns", "library_sha256": D25_SHA256,
}
D36 = SimpleNamespace(
    purpose="performance", backend="dpdk", generator=TREATMENT["generator"],
    seed=12022026, reps=6, warmup_seconds=5, measure_seconds=172,
    variant_order="balanced", registered=[64], active=[8], rate64=[1750], rate4096=[6000],
)
CONTRASTS = (("native", "direct"), ("native", "wrapper"), ("wrapper", "direct"))
JOINT_CPU = ("guest_cpu_us_per_request", "runtime_cpu_us_per_request")
METRICS = (*BASE_METRICS, "p99_from_release_us", "p99_from_send_us")
TIMING_SHIFT = "p99_shift_us"
RUN_METRICS = (*METRICS, TIMING_SHIFT)
# Canonical tables also carry these diagnostics. Check them when supplied.
DIAGNOSTIC_METRICS = (
    "send_lag_p99_us", "release_lag_p999_us",
    "client_thread_cpu_fraction", "client_max_outstanding",
)
ROW_IDENTITY = (*CASE_FIELDS, *TRIAL_COUNTS, *STUDY_FIELDS, *TREATMENT)


def finite_number(raw):
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"nonfinite value {raw!r}")
    return value


def read_object(data, name):
    try:
        result = json.loads(data, object_pairs_hook=unique_object,
                            parse_float=finite_number, parse_constant=finite_number)
    except ValueError as error:
        raise ValueError(f"{name}: {error}") from None
    if not isinstance(result, dict):
        raise ValueError(f"{name}: expected a JSON object")
    return result


def read_schedule(data):
    study = read_object(data, SCHEDULE)
    planned = build_study(D36)
    expected_cases = planned.pop("cases")
    for field, value in planned.items():
        if type(study.get(field)) is not type(value) or study[field] != value:
            raise ValueError(f"{SCHEDULE}: D36 requires {field}={value!r}")

    # prepare-study.py freezes both shapes and filters the schedule for the 4 KiB-only repeat.
    ordered = study.get("cases")
    if not isinstance(ordered, list):
        raise ValueError(f"{SCHEDULE}: expected ordered cases")
    if len(ordered) == 18:
        expected_cases = [case for case in expected_cases if case["size"] == 4096]
    if len(ordered) != len(expected_cases):
        raise ValueError(f"{SCHEDULE}: expected 36 cases or the 18-case 4 KiB subset")
    cases, settings = {}, {}
    for position, (case, expected) in enumerate(zip(ordered, expected_cases), 1):
        if (not isinstance(case, dict) or case.keys() != expected.keys()
                or any(type(case[k]) is not type(v) or case[k] != v for k, v in expected.items())):
            raise ValueError(f"{SCHEDULE}: case {position} must match {expected['id']!r} and its "
                             "seeded position, workload and request counts")
        case_id = case["id"]
        cases[case_id] = case
        settings.setdefault(setting_key(case), {}).setdefault(case["block"], {})[case["variant"]] = case_id
    planned["analysis_scope"] = "performance"
    return planned, cases, settings


def require_context(row, label, context):
    for field, expected in context.items():
        if row[field] != str(expected):
            raise ValueError(f"{label}: {field} must be {expected!r}")


def read_metric(row, label, field):
    try:
        return finite_number(row[field])
    except ValueError as error:
        raise ValueError(f"{label}: invalid {field}: {error}") from None


def read_run_metrics(row, label, required, optional):
    fields = (*required, *(field for field in optional if row.get(field)))
    values = {field: read_metric(row, label, field) for field in fields}
    for field, value in values.items():
        if field != TIMING_SHIFT and value < 0:
            raise ValueError(f"{label}: {field} must be nonnegative")
    return values


def read_runs(data, cases, context):
    runs, values = {}, {}
    required = ("id", *ROW_IDENTITY, "valid", "reason", "pairing_reason", *RUN_METRICS)
    for row, label in csv_rows(data, RUNS, required):
        case_id = row["id"]
        label = f"{label} ({case_id!r})"
        matching_case(row, label, case_id, cases)
        if case_id in runs:
            raise ValueError(f"{label}: duplicate run")
        require_context(row, label, {**context, "generator": TREATMENT["generator"]})
        if row["valid"] == "True":
            if row["reason"]:
                raise ValueError(f"{label}: valid run carries a failure reason")
            require_context(row, label, TREATMENT)
            values[case_id] = read_run_metrics(row, label, RUN_METRICS, DIAGNOSTIC_METRICS)
            intended = Decimal(row["p99_us"])
            release = Decimal(row["p99_from_release_us"])
            final_write = Decimal(row["p99_from_send_us"])
            if not final_write <= release <= intended:
                raise ValueError(f"{label}: p99 origins contradict request timestamp order")
            if Decimal(row[TIMING_SHIFT]) != intended - release:
                raise ValueError(f"{label}: p99 shift differs from the two recorded origins")
        elif row["valid"] == "False":
            if not row["reason"].strip():
                raise ValueError(f"{label}: invalid run requires a reason")
            read_run_metrics(row, label, (), (*RUN_METRICS, *DIAGNOSTIC_METRICS))
        else:
            raise ValueError(f"{label}: expected valid=True or valid=False")
        runs[case_id] = row
    if missing := sorted(cases.keys() - runs.keys()):
        raise ValueError(f"{RUNS}: missing canonical rows for {', '.join(missing)}")
    return runs, values


def complete_triplets(settings, runs, values):
    expected_links = {}
    for blocks in settings.values():
        for trials in blocks.values():
            if all(case_id in values for case_id in trials.values()):
                for case_id in trials.values():
                    if runs[case_id]["pairing_reason"]:
                        raise ValueError(f"{RUNS}: all-valid triplet has pairing exclusion for {case_id!r}")
                for variant in ("native", "wrapper"):
                    expected_links[trials[variant]] = trials["direct"]
    return expected_links


def read_links(data, cases, values, context, expected_links):
    seen = set()
    required_deltas = tuple(f"{metric}_delta_vs_direct" for metric in RUN_METRICS)
    required = ("direct_id", "variant_id", *ROW_IDENTITY, *required_deltas)
    for row, label in csv_rows(data, PAIRS, required):
        case_id = row["variant_id"]
        label = f"{label} ({case_id!r})"
        matching_case(row, label, case_id, cases)
        if case_id in seen:
            raise ValueError(f"{label}: duplicate pair")
        if case_id not in expected_links or row["direct_id"] != expected_links[case_id]:
            raise ValueError(f"{label}: unexpected or cross-linked pair to {row['direct_id']!r}")
        require_context(row, label, {**context, **TREATMENT})

        direct = values[row["direct_id"]]
        variant = values[case_id]
        for metric in (*RUN_METRICS, *DIAGNOSTIC_METRICS):
            column = f"{metric}_delta_vs_direct"
            if column in row and metric in direct and metric in variant:
                value = read_metric(row, label, column)
                if value != variant[metric] - direct[metric]:
                    raise ValueError(f"{label}: {column} differs from the linked run values")
            elif row.get(column):
                raise ValueError(f"{label}: {column} lacks linked run measurements")
        seen.add(case_id)
    if missing := sorted(expected_links.keys() - seen):
        raise ValueError(f"{PAIRS}: missing links for {', '.join(missing)}")


def timing_passes(row):
    # Compare the CSV numbers at the inclusive boundary without binary rounding.
    shift = Decimal(row[TIMING_SHIFT])
    intended = Decimal(row["p99_us"])
    return abs(shift) <= max(Decimal(2), Decimal("0.05") * intended)


def metric_summary(deltas):
    return {
        "median": median(deltas) if deltas else None,
        "min": min(deltas, default=None), "max": max(deltas, default=None),
        "lower": sum(delta < 0 for delta in deltas),
        "equal": sum(delta == 0 for delta in deltas),
        "higher": sum(delta > 0 for delta in deltas),
    }


def summarize_setting(blocks, runs, values):
    complete = {block: trials for block, trials in blocks.items()
                if all(case_id in values for case_id in trials.values())}
    invalid = [{"id": case_id, "reason": runs[case_id]["reason"]}
               for trials in blocks.values() for case_id in trials.values() if case_id not in values]
    timing = {}
    for arm in ("direct", "wrapper", "native"):
        ids = [trials[arm] for trials in blocks.values() if trials[arm] in values]
        failed = [case_id for case_id in ids if not timing_passes(runs[case_id])]
        timing[arm] = dict(valid=len(ids), passed=len(ids) - len(failed),
                           failed=len(failed), failed_ids=failed)

    contrasts = {}
    for left, right in CONTRASTS:
        differences = {
            block: {metric: values[trials[left]][metric] - values[trials[right]][metric]
                    for metric in METRICS}
            for block, trials in complete.items()
        }
        contrasts[f"{left}-minus-{right}"] = {
            "block_deltas": [dict(block=block, deltas=deltas) for block, deltas in differences.items()],
            "metrics": {metric: metric_summary([delta[metric] for delta in differences.values()])
                        for metric in METRICS},
            "joint_cpu_lower_and_intended_p99_no_higher": {
                cpu: sum(delta[cpu] < 0 and delta["p99_us"] <= 0 for delta in differences.values())
                for cpu in JOINT_CPU
            },
        }
    return dict(
        complete_blocks=list(complete),
        blocks=[dict(block=block, order=list(trials), trial_ids=trials) for block, trials in blocks.items()],
        invalid_trials=invalid, timing_bound_by_arm=timing, contrasts=contrasts,
    )


def summarize(study):
    inputs = {name: (study / name).read_bytes() for name in (SCHEDULE, RUNS, PAIRS, LIBRARY)}
    planned, cases, settings = read_schedule(inputs[SCHEDULE])
    library = read_object(inputs[LIBRARY], LIBRARY)
    if library.get("library_sha256") != D25_SHA256:
        raise ValueError(f"{LIBRARY}: expected the selected D25 library SHA-256")
    context = {field: planned[field] for field in STUDY_FIELDS}
    runs, values = read_runs(inputs[RUNS], cases, context)
    read_links(inputs[PAIRS], cases, values, context, complete_triplets(settings, runs, values))
    return {
        "schema_version": 1,
        "study": planned,
        "treatment": TREATMENT,
        "input_sha256": {name: hashlib.sha256(data).hexdigest() for name, data in inputs.items()},
        "settings": [dict(size=size, registered=registered, active=active, rate=rate,
                          **summarize_setting(blocks, runs, values))
                     for (size, registered, active, rate), blocks in sorted(settings.items())],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("study", type=Path)
    parser.add_argument("output", type=Path, help="new JSON summary file")
    args = parser.parse_args()
    try:
        content = json.dumps(summarize(args.study), indent=2, allow_nan=False) + "\n"
        write_output(args.output, content.encode("utf-8"))
    except (OSError, ValueError, csv.Error, RecursionError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()

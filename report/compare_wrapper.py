#!/usr/bin/env python3
"""Summarize block-matched native-minus-wrapper differences for one study."""

import argparse
import csv
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
from statistics import median
import tempfile


CONDITION = ("size", "registered", "active", "rate")
CASE_FIELDS = (*CONDITION, "block", "variant")
VARIANTS = ("direct", "native", "wrapper")
BLOCKS = range(1, 6)
TRIAL_COUNTS = ("warmup", "count")
STUDY_FIELDS = ("purpose", "backend", "analysis_scope", "seed")
TREATMENT_DEFAULTS = {"generator": "python", "library_sha256": ""}
OPTIONAL_TREATMENT_FIELDS = ("pacing", "instrumentation")
PAIR_CONTEXT = (
    *TRIAL_COUNTS, *STUDY_FIELDS, *TREATMENT_DEFAULTS, *OPTIONAL_TREATMENT_FIELDS,
)
METRICS = (
    "guest_cpu_us_per_request", "runtime_cpu_us_per_request",
    "iokernel_cpu_us_per_request", "p99_us", "achieved_rps",
)
SCHEDULE = "study.json"
RUNS = "analysis/runs.csv"
PAIRS = "analysis/paired.csv"


def unique_object(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError(f"{SCHEDULE}: duplicate JSON key {key!r}")
        result[key] = value
    return result


def setting_key(case):
    return tuple(case[field] for field in CONDITION)


def read_schedule(data):
    study = json.loads(data, object_pairs_hook=unique_object)
    if not isinstance(study, dict) or type(study.get("reps")) is not int or study["reps"] != len(BLOCKS):
        raise ValueError(f"{SCHEDULE}: expected a five-block study (reps=5)")
    if not isinstance(study.get("cases"), list) or not study["cases"]:
        raise ValueError(f"{SCHEDULE}: expected a nonempty cases list")

    cases = {}
    seen_ids = set()
    settings = {}
    for case in study["cases"]:
        case_id = case.get("id") if isinstance(case, dict) else None
        if (not isinstance(case_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", case_id)
                or case_id in (".", "..")):
            raise ValueError(f"{SCHEDULE}: invalid case ID {case_id!r}")
        if case_id.casefold() in seen_ids:
            raise ValueError(f"{SCHEDULE}: duplicate case ID {case_id!r}")
        for field in (*CONDITION, "block"):
            if type(case.get(field)) is not int or case[field] < 1:
                raise ValueError(f"{SCHEDULE}: {case_id!r} has invalid {field}")
        if case["active"] > case["registered"]:
            raise ValueError(f"{SCHEDULE}: {case_id!r} has more active than registered connections")
        block, variant = case["block"], case.get("variant")
        if block not in BLOCKS or variant not in VARIANTS:
            raise ValueError(f"{SCHEDULE}: {case_id!r} has invalid block or variant")
        trials = settings.setdefault(setting_key(case), {}).setdefault(block, {})
        if variant in trials:
            raise ValueError(f"{SCHEDULE}: duplicate scheduled variant for {case_id!r}")
        trials[variant] = case_id
        cases[case_id] = case
        seen_ids.add(case_id.casefold())

    for setting, blocks in settings.items():
        if set(blocks) != set(BLOCKS) or any(set(trials) != set(VARIANTS) for trials in blocks.values()):
            raise ValueError(f"{SCHEDULE}: setting {setting} must schedule all three variants in each block")
    study_context = {field: str(study[field]) for field in ("purpose", "backend", "seed", "generator")
                     if field in study}
    study_context.setdefault("generator", "python")
    if "purpose" in study and "backend" in study:
        study_context["analysis_scope"] = "development" if study["backend"] == "tap" else str(study["purpose"])
    return cases, settings, study_context


def csv_rows(data, name, required):
    reader = csv.DictReader(io.StringIO(data.decode("utf-8"), newline=""), strict=True)
    fields = reader.fieldnames or []
    if len(set(fields)) != len(fields):
        raise ValueError(f"{name}: duplicate column names")
    missing = set(required) - set(fields)
    if missing:
        raise ValueError(f"{name}: missing columns: {', '.join(sorted(missing))}")
    for row in reader:
        label = f"{name}:{reader.line_num}"
        if None in row or None in row.values():
            raise ValueError(f"{label}: row width differs from header")
        yield row, label


def matching_case(row, label, case_id, cases):
    if case_id not in cases:
        raise ValueError(f"{label}: unscheduled case ID {case_id!r}")
    case = cases[case_id]
    fields = (*CASE_FIELDS, *(field for field in TRIAL_COUNTS if field in row and field in case))
    for field in fields:
        if row[field] != str(case[field]):
            raise ValueError(f"{label}: {field} differs from scheduled case {case_id!r}")
    return case


def read_runs(data, cases, study_context):
    runs = {}
    for row, label in csv_rows(data, RUNS, ("id", *CASE_FIELDS, "valid", *METRICS)):
        case_id = row["id"]
        if case_id in runs:
            raise ValueError(f"{label}: duplicate run ID {case_id!r}")
        matching_case(row, label, case_id, cases)
        if row["valid"] not in ("True", "False"):
            raise ValueError(f"{label}: expected valid=True or valid=False for {case_id!r}")
        for field, expected in study_context.items():
            if field in row and row[field] != expected:
                raise ValueError(f"{label}: {field} differs from {SCHEDULE}")
        runs[case_id] = row
    if missing := sorted(cases.keys() - runs.keys()):
        raise ValueError(f"{RUNS}: missing {len(missing)} scheduled runs, starting with {missing[0]!r}")
    return runs


def read_links(data, cases, settings, runs, study_context):
    linked = set()
    for row, label in csv_rows(data, PAIRS, ("direct_id", "variant_id", *CASE_FIELDS)):
        case_id = row["variant_id"]
        if case_id in linked:
            raise ValueError(f"{label}: duplicate pair for {case_id!r}")
        case = matching_case(row, label, case_id, cases)
        if case["variant"] == "direct":
            raise ValueError(f"{label}: expected a native or wrapper variant_id")
        direct_id = settings[setting_key(case)][case["block"]]["direct"]
        if row["direct_id"] != direct_id:
            raise ValueError(f"{label}: direct_id for {case_id!r} must be {direct_id!r}")
        for field, expected in study_context.items():
            if field in row and row[field] != expected:
                raise ValueError(f"{label}: {field} differs from {SCHEDULE}")
        direct = runs[direct_id]
        for field in PAIR_CONTEXT:
            if field in row and field in direct and row[field] != direct[field]:
                raise ValueError(f"{label}: {field} differs from direct run {direct_id!r}")
        linked.add(case_id)
    return linked


def run_metrics(row):
    case_id = row["id"]
    if row["valid"] != "True" or row.get("pairing_reason"):
        raise ValueError(f"{RUNS}: paired run {case_id!r} is invalid or excluded from pairing")
    generator = row.get("generator", "python")
    fingerprint = row.get("library_sha256", "")
    if generator == "c-poll-v1":
        if not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
            raise ValueError(f"{RUNS}: missing or malformed compiled library SHA for {case_id!r}")
    elif generator != "python" or fingerprint:
        raise ValueError(f"{RUNS}: inconsistent generator or library SHA for {case_id!r}")
    values = {}
    for metric in METRICS:
        try:
            value = float(row[metric])
        except ValueError:
            raise ValueError(f"{RUNS}: run {case_id!r} has a missing or invalid {metric}") from None
        if not math.isfinite(value):
            raise ValueError(f"{RUNS}: run {case_id!r} has nonfinite {metric}")
        values[metric] = value
    return values


def check_treatment(records, label):
    for field in PAIR_CONTEXT:
        default = TREATMENT_DEFAULTS.get(field)
        context_values = {row.get(field, default) for row in records}
        # The canonical pairing ignores unspecified pacing and instrumentation.
        if field in OPTIONAL_TREATMENT_FIELDS:
            context_values.difference_update((None, ""))
        if len(context_values) > 1:
            raise ValueError(f"{RUNS}: inconsistent {field} in {label}")


def compare_block(trials, runs):
    values = {variant: run_metrics(runs[case_id]) for variant, case_id in trials.items()}
    return {metric: values["native"][metric] - values["wrapper"][metric] for metric in METRICS}


def summarize(settings, runs, linked):
    summary = []
    complete_settings = 0
    signs = {metric: dict(lower=0, equal=0, higher=0) for metric in METRICS}
    for setting, scheduled in sorted(settings.items()):
        blocks = []
        deltas = {metric: [] for metric in METRICS}
        for block, trials in sorted(scheduled.items()):
            has_native = trials["native"] in linked
            has_wrapper = trials["wrapper"] in linked
            if has_native != has_wrapper:
                raise ValueError(f"{PAIRS}: one-sided triplet for {trials['direct']!r}")
            if not has_native and all(runs[i]["valid"] == "True" and runs[i].get("pairing_reason") == ""
                                      for i in trials.values()):
                raise ValueError(f"{PAIRS}: both links missing for accepted block {trials['direct']!r}")
            if has_native:
                for metric, delta in compare_block(trials, runs).items():
                    deltas[metric].append(delta)
                blocks.append(block)

        accepted_records = [runs[case_id] for block in blocks for case_id in scheduled[block].values()]
        check_treatment(accepted_records, f"accepted blocks for setting {setting}")
        metrics = {}
        complete = len(blocks) == len(BLOCKS)
        complete_settings += complete
        for metric, values in deltas.items():
            center = median(values) if values else None
            metrics[metric] = dict(block_deltas=values, median=center,
                                   min=min(values, default=None), max=max(values, default=None))
            if complete:
                sign = "lower" if center < 0 else "higher" if center > 0 else "equal"
                signs[metric][sign] += 1
        summary.append(dict(zip(CONDITION, setting), blocks=blocks, metrics=metrics))
    return dict(planned_settings=len(settings), complete_settings=complete_settings,
                settings=summary, signs=signs)


def compare(study):
    inputs = {name: (study / name).read_bytes() for name in (SCHEDULE, RUNS, PAIRS)}
    cases, settings, study_context = read_schedule(inputs[SCHEDULE])
    runs = read_runs(inputs[RUNS], cases, study_context)
    linked = read_links(inputs[PAIRS], cases, settings, runs, study_context)
    result = summarize(settings, runs, linked)
    result["input_sha256"] = {name: hashlib.sha256(data).hexdigest() for name, data in inputs.items()}
    return result


def write_output(output, content):
    # Publish the fully written file atomically without replacing any existing path.
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        staged = Path(directory) / "summary.json"
        staged.write_bytes(content)
        os.link(staged, output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("study", type=Path, help="directory with study.json and canonical analysis tables")
    parser.add_argument("output", type=Path, help="new JSON summary file")
    args = parser.parse_args()
    try:
        content = json.dumps(compare(args.study), indent=2, allow_nan=False) + "\n"
        write_output(args.output, content.encode("utf-8"))
    except (OSError, ValueError, csv.Error, RecursionError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()

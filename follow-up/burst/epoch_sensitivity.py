#!/usr/bin/env python3
"""Offline CLI: service-epoch sensitivity resampling.

Usage:
    epoch_sensitivity.py MANIFEST_JSON BLOCK_EFFECTS_CSV OUTPUT_JSON

Implements follow-up/burst/epoch-sensitivity.md precisely and with no network.

Two consecutive randomized blocks share one service launch (epoch) per stack;
whole-epoch resampling addresses the within-launch correlation.  For each of the
eight scheduled first-probe p99 contrasts -- linux/junction x 250/1000 us gaps x
the two contrasts B-A and C-B produced by analyze.py -- the two within-block
intended differences that fall in a launch are averaged into that launch's mean.
All 3,125 = 5**5 ordered resamples of the five launch means (with replacement) are
then enumerated and the following are reported:

  * the mean (which equals the mean of every resample statistic),
  * the nearest-rank 0.003125 and 0.996875 quantiles (Bonferroni family of eight,
    0.05 / (2*8) = 1/320 in each tail),
  * all five launch means,
  * the sign of each launch mean,
  * the leave-one-launch-out range (the minimum and maximum of the five
    leave-one-launch-out means, each the mean of the other four launch means).

The original ten-block result (the ten within-block intended differences and their
mean) is reported alongside the sensitivity.  Only intended differences are used.

A non-finite or missing effect is preserved as unresolved and is never dropped:
the affected launch, the affected ten-block mean and every resample statistic that
depends on it become unresolved rather than recomputed on a silently shortened
sample.  Structural defects -- the wrong set of cells, duplicate rows, or an
ambiguous epoch mapping -- are rejected.

Standard library only; no network, no training, no subagents.
"""

import argparse
import csv
import itertools
import json
import math
import sys

# --- Prescribed constants (the exact cells from analyze.py) -------------------
# analyze.py: STACKS = ("linux", "junction"); GAPS = (250, 1000);
# CONTRASTS = (("B", "A"), ("C", "B")) -> "B-A", "C-B"; BLOCKS = 1..10.
STACKS = ("linux", "junction")
GAPS = (250, 1000)
CONTRASTS = ("B-A", "C-B")
BLOCKS = tuple(range(1, 11))

# Two blocks per launch, five launches per stack.
BLOCKS_PER_EPOCH = 2
EPOCHS_PER_STACK = 5
RESAMPLE_COUNT = EPOCHS_PER_STACK ** EPOCHS_PER_STACK  # 3125 ordered resamples
BONFERRONI_FAMILY = 8
# Two-sided 0.05 over a family of eight contrasts: 0.05 / (2*8) = 1/320 each tail.
LOWER_NUM, LOWER_DEN = 1, 320      # 0.003125
UPPER_NUM, UPPER_DEN = 319, 320    # 0.996875

# Tokens that analyze.py / Python emit for a non-finite or unrecorded effect.
_UNRESOLVED_TOKENS = {
    "", "indeterminate", "positive_infinity", "negative_infinity",
    "inf", "-inf", "+inf", "infinity", "-infinity", "+infinity", "nan",
}


class SpecError(Exception):
    """A structural defect of the inputs that must be rejected."""


# --- small numeric helpers ----------------------------------------------------
def as_int(value, where):
    """Coerce an int or an integral float (not a bool) to int, else reject."""
    if isinstance(value, bool) or isinstance(value, float):
        if isinstance(value, float) and value.is_integer():
            return int(value)
        raise SpecError(f"{where}: {value!r} is not an integer")
    if isinstance(value, int):
        return value
    raise SpecError(f"{where}: {value!r} is not an integer")


def csv_uint(text, where):
    if not isinstance(text,str) or not text.isascii() or not text.isdecimal():
        raise SpecError(f"{where}: expected unsigned decimal CSV field")
    return int(text)


def nearest_rank_index(num, den, n):
    """0-based nearest-rank index = ceil(num/den * n) - 1, computed exactly.

    Matches analyze.py's bootstrap nearest-rank rule
    (n*num + den - 1)//den - 1.
    """
    return (n * num + den - 1) // den - 1


def parse_effect(raw):
    """Parse one intended_difference_us field.

    Returns (resolved, value, reason).  A non-finite or missing effect is
    preserved as unresolved (never dropped); a malformed numeric token is a
    structural defect and is rejected.
    """
    if raw is None:
        return (False, None, "missing")
    text = raw.strip() if isinstance(raw, str) else raw
    if text == "":
        return (False, None, "missing")
    if text.lower() in _UNRESOLVED_TOKENS:
        return (False, None, "non-finite")
    try:
        value = float(text)
    except (ValueError, TypeError):
        raise SpecError(f"malformed effect value {raw!r}")
    if not math.isfinite(value):
        return (False, None, "non-finite")
    return (True, value, None)


def sign_of(value):
    if value is None:
        return "unresolved"
    if value > 0:
        return "positive"
    if value < 0:
        return "negative"
    return "zero"


# --- input loading ------------------------------------------------------------
def load_manifest(path):
    """Load and validate the epoch manifest.

    The manifest maps each (stack, gap_us, block) to a service-launch epoch.
    It must carry exactly the 40 records (2 stacks x 2 gaps x 10 blocks).  The
    epoch is stack-specific: for a given (stack, block) both gaps must agree, and
    each stack must have exactly five epochs covering two blocks apiece.
    """
    try:
        with open(path, "r", encoding="utf-8") as stream:
            data = json.load(stream)
    except OSError as err:
        raise SpecError(f"cannot read manifest {path!r}: {err}")
    except json.JSONDecodeError as err:
        raise SpecError(f"manifest is not valid JSON: {err}")

    if isinstance(data, list):
        records = data
    elif isinstance(data, dict):
        if "records" not in data:
            raise SpecError("manifest object must contain a 'records' list")
        records = data["records"]
    else:
        raise SpecError("manifest must be a JSON list or an object with 'records'")
    if not isinstance(records, list):
        raise SpecError("manifest 'records' must be a list")

    mapping = {}
    for number, record in enumerate(records, 1):
        if not isinstance(record, dict):
            raise SpecError(f"manifest record {number}: not an object")
        missing = [f for f in ("stack", "gap_us", "block", "epoch") if f not in record]
        if missing:
            raise SpecError(f"manifest record {number}: missing field(s) {missing}")
        stack = record["stack"]
        epoch = record["epoch"]
        if stack not in STACKS:
            raise SpecError(f"manifest record {number}: unknown stack {stack!r}")
        if not isinstance(epoch, str) or not epoch.strip() or epoch != epoch.strip():
            raise SpecError(
                f"manifest record {number}: epoch must be a nonempty string "
                f"without surrounding whitespace"
            )
        try:
            gap = as_int(record["gap_us"], f"manifest record {number} gap_us")
            block = as_int(record["block"], f"manifest record {number} block")
        except SpecError as err:
            raise SpecError(f"manifest record {number}: {err}")
        if gap not in GAPS:
            raise SpecError(f"manifest record {number}: gap_us {gap} not in {GAPS}")
        if block not in BLOCKS:
            raise SpecError(f"manifest record {number}: block {block} not in {BLOCKS}")
        key = (stack, gap, block)
        if key in mapping:
            raise SpecError(f"manifest: duplicate cell {key}")
        mapping[key] = epoch

    expected = {(s, g, b) for s in STACKS for g in GAPS for b in BLOCKS}
    if set(mapping) != expected:
        missing = sorted(expected - set(mapping))
        extra = sorted(set(mapping) - expected)
        raise SpecError(
            f"manifest cell coverage: missing {missing}; extra {extra}"
        )

    # Epoch structure: stack-specific, five epochs of two blocks each.
    for stack in STACKS:
        for block in BLOCKS:
            low = mapping[(stack, GAPS[0], block)]
            high = mapping[(stack, GAPS[1], block)]
            if low != high:
                raise SpecError(
                    f"ambiguous mapping: {stack} block {block} has different "
                    f"epochs across gaps ({low!r} vs {high!r})"
                )
        groups = {}
        for block in BLOCKS:
            epoch = mapping[(stack, GAPS[0], block)]
            groups.setdefault(epoch, []).append(block)
        if len(groups) != EPOCHS_PER_STACK:
            raise SpecError(
                f"{stack}: {len(groups)} distinct epochs, expected {EPOCHS_PER_STACK}"
            )
        for epoch, blocks in groups.items():
            if len(blocks) != BLOCKS_PER_EPOCH:
                raise SpecError(
                    f"{stack} epoch {epoch!r}: {len(blocks)} blocks, "
                    f"expected {BLOCKS_PER_EPOCH}"
                )
    return mapping


def load_block_effects(path):
    """Load and validate the per-block intended differences.

    Returns {(stack, gap, contrast, block): (resolved, value, reason, raw)}.
    Missing or non-finite effects are preserved as unresolved.  Duplicate or
    out-of-domain rows, and missing cells, are rejected.
    """
    expected_columns = [
        "stack", "gap_us", "contrast", "block",
        "intended_difference_us", "release_difference_us",
    ]
    effects = {}
    try:
        stream = open(path, "r", encoding="utf-8", newline="")
    except OSError as err:
        raise SpecError(f"cannot read block effects {path!r}: {err}")
    with stream as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            raise SpecError("block effects CSV has no header")
        columns = [(c or "").strip() for c in reader.fieldnames]
        if columns != expected_columns:
            raise SpecError(
                f"block effects columns {columns!r}, expected {expected_columns!r}"
            )
        for line, row in enumerate(reader, 2):
            stack = (row.get("stack") or "").strip()
            contrast = (row.get("contrast") or "").strip()
            if stack not in STACKS:
                raise SpecError(f"block effects row {line}: unknown stack {stack!r}")
            if contrast not in CONTRASTS:
                raise SpecError(
                    f"block effects row {line}: unknown contrast {contrast!r}"
                )
            try:
                gap = csv_uint(row.get("gap_us"), f"block effects row {line} gap_us")
                block = csv_uint(row.get("block"), f"block effects row {line} block")
            except SpecError as err:
                raise SpecError(f"block effects row {line}: {err}")
            if gap not in GAPS:
                raise SpecError(
                    f"block effects row {line}: gap_us {gap} not in {GAPS}"
                )
            if block not in BLOCKS:
                raise SpecError(
                    f"block effects row {line}: block {block} not in {BLOCKS}"
                )
            key = (stack, gap, contrast, block)
            if key in effects:
                raise SpecError(f"block effects: duplicate cell {key}")
            resolved, value, reason = parse_effect(row.get("intended_difference_us"))
            effects[key] = (resolved, value, reason,
                            row.get("intended_difference_us"))

    expected_cells = {(s, g, c) for s in STACKS for g in GAPS for c in CONTRASTS}
    for cell in expected_cells:
        for block in BLOCKS:
            key = (*cell, block)
            if key not in effects:
                raise SpecError(f"block effects: missing cell {key}")
    return effects


# --- per-cell computation -----------------------------------------------------
def compute_cell(stack, gap, contrast, manifest, effects):
    """Build the five-launch sensitivity and the ten-block baseline for one cell."""
    # Original ten-block result: the ten within-block intended differences.
    block_effects = []
    all_block_resolved = True
    for block in BLOCKS:
        resolved, value, reason, raw = effects[(stack, gap, contrast, block)]
        if not resolved:
            all_block_resolved = False
        block_effects.append({
            "block": block,
            "intended_difference_us": value,
            "resolved": resolved,
            "unresolved_reason": reason,
        })
    ten_block_mean = None
    if all_block_resolved:
        ten_block_mean = sum(b["intended_difference_us"] for b in block_effects) / len(BLOCKS)
    original_ten_block = {
        "block_effects": block_effects,
        "mean": ten_block_mean,
        "unresolved": not all_block_resolved,
    }

    # Group the ten blocks by their service-launch epoch (stack-specific).
    epoch_to_blocks = {}
    for block in BLOCKS:
        epoch = manifest[(stack, gap, block)]
        epoch_to_blocks.setdefault(epoch, []).append(block)
    ordered_epochs = [epoch for epoch in sorted(epoch_to_blocks,
                                               key=lambda e: min(epoch_to_blocks[e]))]

    launches = []
    launch_means = []
    all_launch_resolved = True
    for epoch in ordered_epochs:
        blocks = sorted(epoch_to_blocks[epoch])
        values = []
        launch_resolved = True
        for block in blocks:
            resolved, value, _reason, _raw = effects[(stack, gap, contrast, block)]
            if resolved:
                values.append(value)
            else:
                launch_resolved = False
        if launch_resolved:
            launch_mean = sum(values) / len(values)
            sign = sign_of(launch_mean)
        else:
            launch_mean = None
            sign = "unresolved"
        all_launch_resolved = all_launch_resolved and launch_resolved
        launches.append({
            "epoch": epoch,
            "blocks": blocks,
            "launch_mean": launch_mean,
            "resolved": launch_resolved,
            "sign": sign,
        })
        launch_means.append(launch_mean)

    cell = {
        "stack": stack,
        "gap_us": gap,
        "contrast": contrast,
        "launches": launches,
        "launch_signs": [launch["sign"] for launch in launches],
        "resample_count": RESAMPLE_COUNT,
        "mean": None,
        "lower_quantile": None,
        "upper_quantile": None,
        "leave_one_out_range": None,
        "original_ten_block": original_ten_block,
        "unresolved": not all_launch_resolved,
    }
    if not all_launch_resolved:
        # Preserve unresolved: do not drop the failed launch or recompute on a
        # shortened sample.  The dependent resample statistics stay unresolved.
        cell["unresolved_reason"] = ("non-finite or missing effect preserved "
                                     "as unresolved (not dropped)")
        return cell

    # All five launch means are finite: enumerate every ordered resample.
    means = list(launch_means)
    resample_means = [
        sum(means[index] for index in draw) / EPOCHS_PER_STACK
        for draw in itertools.product(range(EPOCHS_PER_STACK),
                                      repeat=EPOCHS_PER_STACK)
    ]
    resample_means.sort()
    cell["mean"] = sum(means) / EPOCHS_PER_STACK
    cell["lower_quantile"] = resample_means[
        nearest_rank_index(LOWER_NUM, LOWER_DEN, RESAMPLE_COUNT)]
    cell["upper_quantile"] = resample_means[
        nearest_rank_index(UPPER_NUM, UPPER_DEN, RESAMPLE_COUNT)]
    leave_one_out = [
        sum(means[i] for i in range(EPOCHS_PER_STACK) if i != omitted)
        / (EPOCHS_PER_STACK - 1)
        for omitted in range(EPOCHS_PER_STACK)
    ]
    cell["leave_one_out_range"] = [min(leave_one_out), max(leave_one_out)]
    return cell


def build_report(manifest, effects):
    specification = {
        "source_file": "follow-up/burst/epoch-sensitivity.md",
        "specified": "2026-12-02",
        "resampling_unit": "whole service launch (epoch)",
        "resampling": (f"all {RESAMPLE_COUNT} ordered resamples of the five launch "
                       "means with replacement"),
        "resample_count": RESAMPLE_COUNT,
        "bonferroni_family": BONFERRONI_FAMILY,
        "lower_tail": LOWER_NUM / LOWER_DEN,
        "upper_tail": UPPER_NUM / UPPER_DEN,
        "lower_tail_fraction": [LOWER_NUM, LOWER_DEN],
        "upper_tail_fraction": [UPPER_NUM, UPPER_DEN],
        "nearest_rank_rule": "index = ceil(p*n)-1 on the sorted resample means",
        "intended_only": True,
        "unresolved_policy": ("non-finite or missing effects are preserved as "
                              "unresolved and never dropped"),
        "leave_one_out_rule": ("minimum and maximum of the five leave-one-launch-out "
                               "means, each the mean of the other four launch means"),
        "resolution_note": ("With five launches these empirical endpoints have "
                            "limited resolution."),
        "gates_note": ("The conclusion must also respect the original release-lag, "
                       "headroom and precursor-completion gates; endpoints are "
                       "client observed; stack-specific resampling cannot estimate "
                       "an unpaired fleet effect."),
    }
    validation = {
        "cells": [[stack, gap, contrast]
                  for stack in STACKS for gap in GAPS for contrast in CONTRASTS],
        "blocks_per_cell": len(BLOCKS),
        "manifest_records": len(list(STACKS)) * len(GAPS) * len(BLOCKS),
        "epochs_per_stack": EPOCHS_PER_STACK,
        "blocks_per_epoch": BLOCKS_PER_EPOCH,
        "duplicates_rejected": False,
        "ambiguous_mappings_rejected": False,
    }
    cells = [compute_cell(stack, gap, contrast, manifest, effects)
             for stack in STACKS for gap in GAPS for contrast in CONTRASTS]
    return {
        "schema_version": 1,
        "specification": specification,
        "validation": validation,
        "cells": cells,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Offline service-epoch sensitivity resampling "
                    "(epoch-sensitivity.md).",
        allow_abbrev=False,
    )
    parser.add_argument("manifest_json", metavar="MANIFEST_JSON")
    parser.add_argument("block_effects_csv", metavar="BLOCK_EFFECTS_CSV")
    parser.add_argument("output_json", metavar="OUTPUT_JSON")
    args = parser.parse_args(argv)

    try:
        manifest = load_manifest(args.manifest_json)
        effects = load_block_effects(args.block_effects_csv)
        report = build_report(manifest, effects)
    except SpecError as err:
        print(f"epoch_sensitivity: {err}", file=sys.stderr)
        return 1

    with open(args.output_json, "w", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, sort_keys=False)
        stream.write("\n")

    unresolved = [c for c in report["cells"] if c["unresolved"]]
    print(
        f"epoch_sensitivity: {len(report['cells'])} cells, "
        f"{len(unresolved)} unresolved, written {args.output_json}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

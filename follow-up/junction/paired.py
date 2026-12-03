"""Offline decision for the frozen Junction ten-block primary endpoint."""

from fractions import Fraction
from math import comb, isfinite
from random import Random
import re
from statistics import fmean, mean
from sys import float_info


_BLOCKS = range(1, 11)
_EXPECTED_RPS = 4000
_WINDOW_PREFIXES = ("", "subset_")


def _validate_measurement(row, field, label, upper=float_info.max):
    value = row.get(field)
    if type(value) not in (int, float) or not 0 <= value <= upper:
        raise ValueError(f"{label} has an out-of-range or invalid {field}")


def _index_cells(cells):
    if type(cells) not in (list, tuple) or len(cells) != 2 * len(_BLOCKS):
        raise ValueError("Expected exactly twenty co-running rows")

    indexed = {}
    for row in cells:
        if type(row) is not dict:
            raise ValueError("Each co-running row must be a dictionary")
        block = row.get("block")
        role = row.get("role")
        if type(block) is not int or block not in _BLOCKS:
            raise ValueError("Each row must belong to an integer block from 1 to 10")
        if type(role) is not str or role not in ("baseline", "candidate"):
            raise ValueError(f"Block {block} has an invalid role")
        label = f"Block {block} {role}"
        key = (block, role)
        if key in indexed:
            raise ValueError(f"{label} is duplicated")

        for field, expected in (
            ("seed", 78100 + block),
            ("order", "AB" if block % 2 else "BA"),
            ("expected_rps", _EXPECTED_RPS),
        ):
            value = row.get(field)
            if type(value) is not type(expected) or value != expected:
                raise ValueError(f"{label} has an invalid {field}")
        digest = row.get("schedule_sha256")
        if type(digest) is not str or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise ValueError(f"{label} has an invalid schedule_sha256")

        _validate_measurement(row, "work_mib_s", label)
        _validate_measurement(row, "common_ref_mib_s", label)
        if row["common_ref_mib_s"] == 0:
            raise ValueError(f"{label} requires a positive common_ref_mib_s")
        if type(row.get("verified")) is not bool:
            raise ValueError(f"{label} requires a boolean verified flag")
        for prefix in _WINDOW_PREFIXES:
            for metric in ("first_us", "whole_us", "achieved"):
                _validate_measurement(row, prefix + metric, label)
            _validate_measurement(row, prefix + "pacing", label, upper=1)
            failure_field = prefix + "failed"
            failures = row.get(failure_field)
            if type(failures) is not int or failures < 0:
                raise ValueError(f"{label} has an invalid {failure_field} count")
        indexed[key] = row
    return indexed


def _qualifies(row):
    return row["verified"] and all(
        row[prefix + "first_us"] <= 200
        and row[prefix + "whole_us"] <= 200
        and row[prefix + "achieved"] >= 0.98 * _EXPECTED_RPS
        and row[prefix + "pacing"] >= 0.99
        and row[prefix + "failed"] == 0
        for prefix in _WINDOW_PREFIXES
    )


def _arithmetic_mean(values):
    try:
        return fmean(values)
    except OverflowError:
        # A sum of finite deltas can overflow even when their mean is finite.
        return mean(values)


def _bootstrap_interval(deltas):
    if all(delta == deltas[0] for delta in deltas):
        return deltas[0], deltas[0]

    draw = Random(20261203).choices
    means = sorted(_arithmetic_mean(draw(deltas, k=len(deltas))) for _ in range(100_000))
    return means[2_499], means[97_499]


def decision(cells):
    """Return paired deltas, role qualification flags, and the primary verdict.

    Cells are a list or tuple of dictionaries in any order. Invalid paired
    inputs raise ValueError. Every valid pair contributes to the estimates.
    """
    indexed = _index_cells(cells)
    pairs = []
    positive_signs = 0
    negative_signs = 0
    for block in _BLOCKS:
        baseline = indexed[block, "baseline"]
        candidate = indexed[block, "candidate"]
        if candidate["schedule_sha256"].lower() != baseline["schedule_sha256"].lower():
            raise ValueError(f"Block {block} has mismatched schedule hashes")
        reference = baseline["common_ref_mib_s"]
        if candidate["common_ref_mib_s"] != reference:
            raise ValueError(f"Block {block} has mismatched common references")

        baseline_work = baseline["work_mib_s"]
        candidate_work = candidate["work_mib_s"]
        work_difference = Fraction(candidate_work) - Fraction(baseline_work)
        try:
            delta = float(work_difference / Fraction(reference))
        except OverflowError:
            raise ValueError(f"Block {block} has a nonfinite normalized delta") from None
        if not isfinite(delta):
            raise ValueError(f"Block {block} has a nonfinite normalized delta")

        # A positive denominator preserves the sign, even if the quotient underflows.
        positive_signs += candidate_work > baseline_work
        negative_signs += candidate_work < baseline_work
        pairs.append({
            "block": block,
            "delta": delta,
            "baseline_qualifies": _qualifies(baseline),
            "candidate_qualifies": _qualifies(candidate),
        })

    deltas = [pair["delta"] for pair in pairs]
    lower95, upper95 = _bootstrap_interval(deltas)
    non_ties = positive_signs + negative_signs
    sign_tail = sum(comb(non_ties, k) for k in range(min(positive_signs, negative_signs) + 1))
    qualifying_pairs = sum(
        pair["baseline_qualifies"] and pair["candidate_qualifies"] for pair in pairs
    )
    return {
        "pairs": pairs,
        "mean_delta": _arithmetic_mean(deltas),
        "lower95": lower95,
        "upper95": upper95,
        "two_sided_sign_p": min(1.0, 2 * sign_tail / 2 ** non_ties),
        "both_qualifying_pairs": qualifying_pairs,
        "positive": qualifying_pairs == len(_BLOCKS) and lower95 >= 0.10,
    }

"""Count the signs of complete qs-grid setting medians against direct."""

import argparse
import hashlib
from itertools import product
import json
import math
from pathlib import Path
import statistics


STUDY = "qs-grid"
BLOCKS = 5
PLANNED_CASES = 540
DIMENSIONS = ("size", "registered", "active", "rate")
COUNT_FIELDS = ("planned_blocks", "valid_blocks", "paired_blocks")
COMPARISONS = ("wrapper", "native")
VARIANTS = ("direct", *COMPARISONS)
METRICS = (
    "guest_cpu_us_per_request",
    "runtime_cpu_us_per_request",
    "p99_us",
    "iokernel_cpu_us_per_request",
    "achieved_rps",
)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON field {key!r}")
        result[key] = value
    return result


def finite_float(token):
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"nonfinite JSON number {token}")
    return value


def integer(value):
    if type(value) is not int:
        raise ValueError("expected a JSON integer")
    return value


def cell_integer(value):
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        raise ValueError("expected a nonnegative integer string in a cell")
    return int(value)


def row_key(row, read_integer):
    variant = row["variant"]
    if variant not in VARIANTS:
        raise ValueError(f"unknown variant {variant!r}")
    return tuple(read_integer(row[field]) for field in DIMENSIONS), variant


def read_settings(cells, valid_cases):
    if not isinstance(cells, list) or len(cells) != PLANNED_CASES // BLOCKS:
        raise ValueError("expected 108 cells")

    settings = {}
    counted_valid = 0
    for row in cells:
        key, variant = row_key(row, cell_integer)
        variants = settings.setdefault(key, {})
        if variant in variants:
            raise ValueError(f"duplicate cell for {key} {variant}")
        counts = {field: cell_integer(row[field]) for field in COUNT_FIELDS}
        planned, valid, paired = (counts[field] for field in COUNT_FIELDS)
        if planned != BLOCKS or not 0 <= paired <= valid <= BLOCKS:
            raise ValueError(f"invalid block counts for {key} {variant}")
        variants[variant] = counts
        counted_valid += valid

    planned_settings = set()
    for size in (64, 4096):
        rates = {rate for payload, _, _, rate in settings if payload == size}
        if len(rates) != 3 or min(rates) <= 0:
            raise ValueError(f"expected three positive rates for size {size}")
        planned_settings.update(product((size,), (64, 256), (1, 16, 64), rates))
    if settings.keys() != planned_settings or any(
        len(variants) != len(VARIANTS) for variants in settings.values()
    ):
        raise ValueError("cells do not cover the full grid of settings and variants")
    for key, variants in settings.items():
        direct_valid = variants["direct"]["valid_blocks"]
        for variant in COMPARISONS:
            if variants[variant]["paired_blocks"] > direct_valid:
                raise ValueError(f"{variant} paired blocks exceed direct valid blocks for {key}")
    if counted_valid != valid_cases:
        raise ValueError("cell valid counts do not sum to the declared valid count")
    return settings


def read_medians(contrasts, settings):
    if not isinstance(contrasts, list):
        raise ValueError("expected an array of contrasts")
    expected = {
        (key, variant): variants[variant]["paired_blocks"]
        for key, variants in settings.items()
        for variant in COMPARISONS
        if variants[variant]["paired_blocks"] > 0
    }
    medians = {}
    for row in contrasts:
        key = row_key(row, integer)
        if key not in expected or key in medians:
            raise ValueError(f"unexpected or duplicate contrast for {key}")
        paired = expected[key]
        per_metric = {}
        for metric in METRICS:
            details = row["metrics"][metric]
            deltas, median = details["block_deltas"], details["median"]
            if (
                integer(details["n"]) != paired
                or not isinstance(deltas, list)
                or len(deltas) != paired
                or any(type(delta) not in (int, float) for delta in deltas)
                or type(median) not in (int, float)
                or median != statistics.median(deltas)
            ):
                raise ValueError(f"invalid contrast for {key}, metric {metric}")
            per_metric[metric] = median
        medians[key] = per_metric
    if medians.keys() != expected.keys():
        raise ValueError("missing contrast for a cell with paired blocks")
    return medians


def sign(value):
    if value < 0:
        return "lower"
    if value > 0:
        return "higher"
    return "equal"


def overview(raw):
    summary = json.loads(
        raw,
        object_pairs_hook=unique_object,
        parse_float=finite_float,
        parse_constant=finite_float,
    )
    if summary["study"] != STUDY or integer(summary["planned"]) != PLANNED_CASES:
        raise ValueError(f"expected study {STUDY} with {PLANNED_CASES} planned cases")
    valid, complete = integer(summary["valid"]), integer(summary["complete"])
    if not 0 <= valid <= complete <= PLANNED_CASES:
        raise ValueError("invalid study valid and complete counts")
    settings = read_settings(summary["cells"], valid)
    medians = read_medians(summary["contrasts"], settings)

    signs = {
        variant: {metric: dict(lower=0, equal=0, higher=0) for metric in METRICS}
        for variant in COMPARISONS
    }
    incomplete = []
    for key, variants in sorted(settings.items()):
        if any(
            counts["valid_blocks"] != BLOCKS or counts["paired_blocks"] != BLOCKS
            for counts in variants.values()
        ):
            incomplete.append({"key": dict(zip(DIMENSIONS, key)), "variants": variants})
            continue
        for variant in COMPARISONS:
            for metric, median in medians[key, variant].items():
                signs[variant][metric][sign(median)] += 1

    return {
        "study": STUDY,
        "input_sha256": hashlib.sha256(raw).hexdigest(),
        "planned_settings": len(settings),
        "complete_settings": len(settings) - len(incomplete),
        "valid_cases": valid,
        "incomplete_settings": incomplete,
        "signs": signs,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()

    try:
        result = json.dumps(overview(args.input.read_bytes()), indent=2) + "\n"
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(result)
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Create a seeded schedule for a paired Junction benchmark study."""
import argparse
from itertools import permutations
import json
from pathlib import Path
import random
import tempfile


MAX_TRIAL_REQUESTS = 1_000_000
MAX_COMPILED_PHASE_REQUESTS = 4_000_000
MAX_COMPILED_TRIAL_REQUESTS = 5_000_000
VARIANTS = ("direct", "wrapper", "native")
VARIANT_ORDERS = tuple(permutations(VARIANTS))


def parse_args(parser):
    parser.add_argument("--output", required=True, type=Path, help="new study directory")
    parser.add_argument("--purpose", required=True, choices=("development", "performance"))
    parser.add_argument("--backend", required=True, choices=("tap", "dpdk"))
    parser.add_argument("--generator", choices=("python", "c-poll-v1"),
                        help="study-wide client generator (default: python)")
    dimensions = ("registered", "active", "rate64", "rate4096")
    for dimension in dimensions:
        parser.add_argument(f"--{dimension}", required=True, type=int, action="append")
    parser.add_argument("--reps", required=True, type=int)
    parser.add_argument("--warmup-seconds", required=True, type=int)
    parser.add_argument("--measure-seconds", required=True, type=int)
    parser.add_argument("--seed", required=True, type=int)
    parser.add_argument("--variant-order", choices=("balanced",),
                        help="cycle through shuffled variant permutations per workload cell")
    args = parser.parse_args()

    for dimension in dimensions:
        values = getattr(args, dimension)
        if len(values) != len(set(values)):
            parser.error(f"--{dimension} cannot contain duplicate values")

    if any(not 1 <= count <= 256 for count in args.registered + args.active):
        parser.error("--registered and --active must be between 1 and 256")
    if max(args.active) > min(args.registered):
        parser.error("every --active value must fit every --registered value")
    if args.reps <= 0:
        parser.error("--reps must be positive")
    if args.warmup_seconds < 0 or args.measure_seconds <= 0:
        parser.error("--warmup-seconds must be nonnegative and --measure-seconds positive")
    if args.purpose == "performance" and args.backend == "tap":
        parser.error("performance studies require --backend dpdk")

    trial_seconds = args.warmup_seconds + args.measure_seconds
    phase_seconds = max(args.warmup_seconds, args.measure_seconds)
    compiled = args.generator == "c-poll-v1"
    trial_limit = MAX_COMPILED_TRIAL_REQUESTS if compiled else MAX_TRIAL_REQUESTS
    for size, rates in ((64, args.rate64), (4096, args.rate4096)):
        if min(rates) <= 0:
            parser.error(f"--rate{size} values must be positive")
        max_rate = max(rates)
        if compiled and max_rate * phase_seconds > MAX_COMPILED_PHASE_REQUESTS:
            parser.error(f"--rate{size} exceeds the {MAX_COMPILED_PHASE_REQUESTS:,}-request phase limit")
        if max_rate * trial_seconds > trial_limit:
            parser.error(f"--rate{size} exceeds the {trial_limit:,}-request trial limit")
    return args


def build_study(args):
    rates_by_size = ((64, sorted(args.rate64)), (4096, sorted(args.rate4096)))
    groups = [
        (registered, active, size, rate)
        for registered in sorted(args.registered)
        for active in sorted(args.active)
        for size, rates in rates_by_size
        for rate in rates
    ]
    rng = random.Random(args.seed)
    orders_by_group = {}
    cases = []
    for block in range(1, args.reps + 1):
        order_index = (block - 1) % len(VARIANT_ORDERS)
        block_groups = groups.copy()
        rng.shuffle(block_groups)
        for group in block_groups:
            registered, active, size, rate = group
            if args.variant_order == "balanced":
                if order_index == 0:
                    orders = list(VARIANT_ORDERS)
                    rng.shuffle(orders)
                    orders_by_group[group] = orders
                variants = orders_by_group[group][order_index]
            else:
                variants = list(VARIANTS)
                rng.shuffle(variants)
            group_id = f"b{block}-r{registered}-a{active}-s{size}-q{rate}"
            for variant in variants:
                cases.append({
                    "id": f"{group_id}-{variant}",
                    "block": block,
                    "variant": variant,
                    "registered": registered,
                    "active": active,
                    "size": size,
                    "rate": rate,
                    "warmup": rate * args.warmup_seconds,
                    "count": rate * args.measure_seconds,
                })
    study = {
        "schema_version": 1,
        "purpose": args.purpose,
        "backend": args.backend,
        "seed": args.seed,
        "reps": args.reps,
        "warmup_seconds": args.warmup_seconds,
        "measure_seconds": args.measure_seconds,
        "cases": cases,
    }
    if args.generator is not None:
        study["generator"] = args.generator
    if args.variant_order is not None:
        study["variant_order"] = args.variant_order
    return study


def write_study(output, study):
    # Claim the directory exclusively before staging the JSON for publication.
    output.mkdir()
    staged = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=output, delete=False
        ) as stream:
            staged = Path(stream.name)
            json.dump(study, stream, indent=2)
            stream.write("\n")
        staged.replace(output / "study.json")
    except BaseException:
        if staged is not None:
            staged.unlink(missing_ok=True)
        output.rmdir()
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    args = parse_args(parser)
    study = build_study(args)
    try:
        write_study(args.output, study)
    except OSError as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()

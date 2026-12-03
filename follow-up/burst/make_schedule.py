#!/usr/bin/env python3
"""Generate a blocked Memcached burst schedule as TSV."""

import argparse
import csv
import random


def schedule_rows(seed, cycles_per_arm, gap_us, near_us, spacing_us):
    rng = random.Random(seed)
    for triplet in range(cycles_per_arm):
        arms = list("ABC")
        rng.shuffle(arms)
        probe_conn = (seed + triplet) % 2

        keys = [rng.randrange(64)]
        for _ in range(8):
            # Draw uniformly from the keys other than the immediately previous key.
            key = rng.randrange(63)
            if key >= keys[-1]:
                key += 1
            keys.append(key)

        for slot, arm in enumerate(arms):
            cycle = 3 * triplet + slot
            probe_us = gap_us + (gap_us + 750) * cycle
            primer_us = probe_us - (gap_us if arm == "A" else near_us)
            primer_conn = probe_conn if arm == "C" else 1 - probe_conn
            yield cycle, arm, -1, primer_conn, 1000 * primer_us, keys[0]

            for position, key in enumerate(keys[1:], start=1):
                offset_us = probe_us + (position - 1) * spacing_us
                yield cycle, arm, position, probe_conn, 1000 * offset_us, key


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("output", metavar="OUT.tsv")
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--cycles-per-arm", type=int, required=True)
    parser.add_argument("--gap-us", type=int, required=True)
    parser.add_argument("--near-us", type=int, required=True)
    parser.add_argument("--spacing-us", type=int, required=True)
    args = parser.parse_args()

    if args.cycles_per_arm <= 0 or args.cycles_per_arm % 2:
        parser.error("--cycles-per-arm must be positive and even")
    if not 0 < args.near_us < args.gap_us:
        parser.error("require 0 < --near-us < --gap-us")
    if not 0 < 7 * args.spacing_us < 750:
        parser.error("--spacing-us must be positive and below 750 / 7")

    try:
        with open(args.output, "x", encoding="ascii", newline="") as stream:
            writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
            writer.writerow(("ordinal", "cycle", "arm", "position", "conn", "offset_ns", "key"))
            rows = schedule_rows(
                args.seed, args.cycles_per_arm, args.gap_us, args.near_us, args.spacing_us
            )
            for ordinal, row in enumerate(rows):
                writer.writerow((ordinal, *row))
    except OSError as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Summarize paired CPU differences for the two observed server processes."""

import argparse
import csv
import hashlib
import json
import math
from pathlib import Path
from statistics import median
import sys

if __name__ == "__main__":
    # Running the report should only publish the requested output file.
    sys.dont_write_bytecode = True

import compare_wrapper as canonical


HOST = "server/host.json"
CONTRASTS = (("native", "direct"), ("wrapper", "direct"), ("native", "wrapper"))


def integer(value, field, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError(f"{field} must be an integer >= {minimum}")
    return value


def unique_object(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("duplicate JSON object key")
    return obj


def identity(sample):
    exe = sample["exe"]
    return (integer(sample["pid"], "sample pid", 1),
            integer(sample["starttime"], "sample starttime"),
            integer(exe["device"], "executable device"),
            integer(exe["inode"], "executable inode", 1))


def process_ticks(host, role, pid, hz, echoes, row):
    start = host["samples"]["start"][role]
    end = host["samples"]["end"][role]
    initial = identity(start)
    if initial[0] != pid or initial != identity(end):
        raise ValueError(f"{role}: process identity differs between host metadata and samples")

    ticks = 0
    for field in ("utime", "stime"):
        label = f"{role}.{field}"
        ticks += integer(integer(end[field], label) - integer(start[field], label),
                         f"{label} increment")
    ns = ticks * 1_000_000_000 // hz
    if integer(host[f"{role}_cpu_ns"], f"{role}_cpu_ns") != ns:
        raise ValueError(f"{role}: recorded CPU nanoseconds differ from sampled ticks")
    per_echo = float(row[f"{role}_cpu_us_per_request"])
    if not math.isclose(per_echo, ns / 1000 / echoes, rel_tol=1e-12):
        raise ValueError(f"{role}: canonical CPU per echo differs from sampled ticks")
    return ticks


def case_cpu(study, case, row, digests):
    case_id = case["id"]
    root = Path("runs") / case_id
    receipt_path = root / "execution.json"
    host_path = root / HOST
    try:
        receipt_bytes = (study / receipt_path).read_bytes()
        receipt = json.loads(receipt_bytes, object_pairs_hook=unique_object)
        if receipt["complete"] is not True or receipt["plan"]["id"] != case_id:
            raise ValueError("execution receipt is incomplete or has a different plan ID")
        entry = receipt["artifacts"][HOST]
        host_bytes = (study / host_path).read_bytes()
        host_digest = hashlib.sha256(host_bytes).hexdigest()
        if (integer(entry["bytes"], "receipt host byte count") != len(host_bytes)
                or entry["sha256"] != host_digest):
            raise ValueError("host.json byte count or SHA-256 differs from the execution receipt")
        host = json.loads(host_bytes, object_pairs_hook=unique_object)
        if host["complete"] is not True:
            raise ValueError("host.json is incomplete")
        hz = integer(host["clock_ticks_per_second"], "clock_ticks_per_second", 1)
        runtime_pid = integer(host["runtime_pid"], "runtime_pid", 1)
        iokernel_pid = integer(host["network_pid"], "network_pid", 1)
        if runtime_pid == iokernel_pid:
            raise ValueError("runtime and iokernel must have distinct PIDs")
        count = integer(case["count"], "scheduled count", 1)
        if row["csv_measure_validated"] != str(count):
            raise ValueError("csv_measure_validated differs from the scheduled count")
        echoes = int(row["csv_measure_validated"])
        ticks = (process_ticks(host, "runtime", runtime_pid, hz, echoes, row)
                 + process_ticks(host, "iokernel", iokernel_pid, hz, echoes, row))
    except (KeyError, OSError, TypeError, ValueError, RecursionError) as error:
        raise ValueError(f"{case_id}: {error}") from None

    digests[receipt_path.as_posix()] = hashlib.sha256(receipt_bytes).hexdigest()
    digests[host_path.as_posix()] = host_digest
    return ticks, hz, echoes


def canonical_bytes(study, name, digests):
    data = (study / name).read_bytes()
    if hashlib.sha256(data).hexdigest() != digests[name]:
        raise ValueError(f"{name}: changed since canonical pairing validation")
    return data


def analyze(study):
    paired = canonical.compare(study)
    digests = paired["input_sha256"]
    cases, schedule, context = canonical.read_schedule(
        canonical_bytes(study, canonical.SCHEDULE, digests))
    runs = canonical.read_runs(canonical_bytes(study, canonical.RUNS, digests), cases, context)

    settings = []
    signs = {f"{left}-{right}": dict(lower=0, equal=0, higher=0) for left, right in CONTRASTS}
    common_hz = None
    for row in paired["settings"]:
        blocks = row["blocks"]
        block_ticks = []
        echoes_by_block = []
        scheduled = schedule[canonical.setting_key(row)]
        for block in blocks:
            totals = {}
            for variant, case_id in scheduled[block].items():
                ticks, hz, echoes = case_cpu(study, cases[case_id], runs[case_id], digests)
                if common_hz is None:
                    common_hz = hz
                if hz != common_hz:
                    raise ValueError(f"{case_id}: tick frequency differs from the study's {common_hz} Hz")
                if totals and echoes != block_echoes:
                    raise ValueError(f"{case_id}: validated echo count differs within its triplet")
                totals[variant] = ticks
                block_echoes = echoes
            block_ticks.append(totals)
            echoes_by_block.append(block_echoes)

        contrasts = {}
        for left, right in CONTRASTS:
            name = f"{left}-{right}"
            ticks = [totals[left] - totals[right] for totals in block_ticks]
            values = [delta * 1_000_000 / (common_hz * echoes)
                      for delta, echoes in zip(ticks, echoes_by_block)]
            center = median(values) if values else None
            contrasts[name] = dict(ticks=ticks, us_per_echo=values, median_us_per_echo=center,
                                   min=min(values, default=None), max=max(values, default=None))
            if len(blocks) == len(canonical.BLOCKS):
                sign = "lower" if center < 0 else "higher" if center > 0 else "equal"
                signs[name][sign] += 1

        setting = {field: row[field] for field in canonical.CONDITION}
        settings.append(dict(setting, blocks=blocks, validated_echoes=echoes_by_block,
                             contrasts=contrasts))

    return dict(
        decision="D31",
        scope=("Sum of whole-runtime and iokernel /proc CPU deltas on the study server. "
               "Guest CPU is already included in whole-runtime CPU. The processes are sampled "
               "sequentially and the sum covers their two observation windows."),
        clock_ticks_per_second=common_hz,
        planned_settings=paired["planned_settings"],
        complete_settings=paired["complete_settings"],
        settings=settings,
        signs=signs,
        input_sha256=digests,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("study", type=Path, help="directory with canonical tables and run receipts")
    parser.add_argument("output", type=Path, help="new JSON summary file")
    args = parser.parse_args()
    try:
        content = json.dumps(analyze(args.study), indent=2, allow_nan=False) + "\n"
        canonical.write_output(args.output, content.encode("utf-8"))
    except (OSError, ValueError, csv.Error, OverflowError, RecursionError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()

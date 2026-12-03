#!/usr/bin/env python3
"""Summarize dispatch timing from a raw request CSV."""
import argparse
import csv
import hashlib
import io
import json
import os
from pathlib import Path


NS_PER_SECOND = 1_000_000_000
NS_PER_MILLISECOND = 1_000_000
MS_PER_SECOND = 1000
CLOCK_FIELDS = ("intended_ns", "release_ns", "send_ns", "complete_ns")
REQUIRED_FIELDS = ("phase", "status", *CLOCK_FIELDS)
ACTUAL_EVENTS = ("released", "sent", "completed")


class HashingReader(io.RawIOBase):
    """Hash the same bytes that feed the CSV decoder."""

    def __init__(self, source):
        self.source = source
        self.sha256 = hashlib.sha256()

    def readable(self):
        return True

    def readinto(self, buffer):
        size = self.source.readinto(buffer)
        if size:
            self.sha256.update(memoryview(buffer)[:size])
        return size


def summarize(rows, rate, count, seconds):
    header = next(rows, [])
    invalid_fields = [field for field in REQUIRED_FIELDS if header.count(field) != 1]
    if invalid_fields:
        raise ValueError(f"expected one CSV column each for {', '.join(invalid_fields)}")
    phase_column, status_column, *clock_columns = (header.index(field) for field in REQUIRED_FIELDS)

    per_second = {event: [0] * seconds for event in ACTUAL_EVENTS}
    after_window = dict.fromkeys(ACTUAL_EVENTS, 0)
    sends_per_ms = [0] * (seconds * MS_PER_SECOND)
    origin = None
    measured = 0
    for row in rows:
        line = rows.line_num
        if len(row) != len(header):
            raise ValueError(f"CSV line {line} has {len(row)} fields, expected {len(header)}")
        phase = row[phase_column]
        if phase == "warmup":
            continue
        if phase != "measure":
            raise ValueError(f"CSV line {line} has unknown phase {phase!r}")
        if measured == count:
            raise ValueError(f"CSV line {line} exceeds the expected {count} measured rows")
        if row[status_column] != "ok":
            raise ValueError(f"CSV line {line} has status {row[status_column]!r}, expected 'ok'")

        try:
            clocks = [int(row[column]) for column in clock_columns]
        except ValueError:
            raise ValueError(f"CSV line {line} requires integer clock values") from None
        intended, release, send, complete = clocks
        if not 0 <= intended <= release <= send <= complete:
            raise ValueError(f"CSV line {line} has negative or out-of-order clocks")
        if origin is None:
            origin = intended
        expected = origin + measured * NS_PER_SECOND // rate
        if intended != expected:
            raise ValueError(f"CSV line {line} has intended_ns {intended}, expected {expected}")

        for event, tick in zip(ACTUAL_EVENTS, (release, send, complete)):
            second = (tick - origin) // NS_PER_SECOND
            if second < seconds:
                per_second[event][second] += 1
            else:
                after_window[event] += 1
        millisecond = (send - origin) // NS_PER_MILLISECOND
        if millisecond < len(sends_per_ms):
            sends_per_ms[millisecond] += 1
        measured += 1

    if measured != count:
        raise ValueError(f"expected {count} measured rows, found {measured}")

    sends_per_ms.sort()
    ms_count = len(sends_per_ms)
    p99_rank = (99 * ms_count + 99) // 100
    return {
        "intended": [rate] * seconds,
        **per_second,
        "after_window": after_window,
        "sent_per_ms": {"bins": ms_count, "p99": sends_per_ms[p99_rank - 1], "max": sends_per_ms[-1]},
        "interior_send_98pct": all(100 * sent >= 98 * rate for sent in per_second["sent"][1:-1]),
    }


def read_summary(path, rate, count, seconds):
    with path.open("rb", buffering=0) as source:
        before = os.fstat(source.fileno())
        hashing = HashingReader(source)
        with io.TextIOWrapper(io.BufferedReader(hashing), encoding="utf-8-sig", newline="") as stream:
            summary = summarize(csv.reader(stream, strict=True), rate, count, seconds)
        after = os.fstat(source.fileno())
    if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
        after.st_size, after.st_mtime_ns, after.st_ctime_ns
    ):
        raise ValueError("input CSV changed while it was being read")
    summary["input_sha256"] = hashing.sha256.hexdigest()
    return summary


def write_summary(path, summary):
    contents = json.dumps(summary) + "\n"
    stream = path.open("x", encoding="utf-8", newline="\n")
    try:
        with stream:
            stream.write(contents)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw_requests_csv", type=Path, metavar="RAW_REQUESTS_CSV")
    parser.add_argument("--rate", type=int, required=True)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True, metavar="NEW_JSON")
    args = parser.parse_args()

    if args.rate <= 0 or args.count <= 0:
        parser.error("--rate and --count must be positive")
    seconds, remainder = divmod(args.count, args.rate)
    if remainder:
        parser.error("--count must be a multiple of --rate")
    if not 3 <= seconds <= 3600:
        parser.error("the scheduled window must be between 3 and 3600 seconds")

    try:
        if os.path.lexists(args.output):
            raise FileExistsError(f"output already exists: {args.output}")
        summary = read_summary(args.raw_requests_csv, args.rate, args.count, seconds)
        write_summary(args.output, summary)
    except (OSError, ValueError, csv.Error) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Build and check the production verified_compress CLI."""

import csv
from pathlib import Path
import re
import subprocess
import tempfile


HEADER = ["monotonic_ns", "thread_cpu_ns", "units", "verified_bytes", "compressed_bytes"]
RECORD_BYTES = 64 * 1024
TILE_BYTES = 4 * 1024
INTERVAL_NS = 10_000_000
DURATION_NS = 1_000_000_000


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def run(executable, *args):
    return subprocess.run(
        [executable, *args], capture_output=True, text=True, timeout=20
    )


def check_csv(output):
    with output.open(encoding="ascii", newline="") as stream:
        reader = csv.reader(stream)
        require(next(reader, None) == HEADER, "incorrect CSV header")
        rows = [tuple(map(int, row)) for row in reader]

    require(3 <= len(rows) <= DURATION_NS // INTERVAL_NS + 2, "incorrect sample count")
    start_ns, start_cpu, *baseline = rows[0]
    require(start_ns > 0 and start_cpu >= 0, "invalid baseline clocks")
    require(baseline == [0, 0, 0], "baseline work counters must be zero")
    require(rows[-1][0] - start_ns >= DURATION_NS, "stopped before the deadline")
    require(rows[-1][1] > start_cpu, "no measured thread CPU time")

    for i, (previous, row) in enumerate(zip(rows, rows[1:]), start=1):
        now, cpu, units, verified, compressed = row
        last_ns, last_cpu, last_units, last_verified, last_compressed = previous
        require(now > last_ns and cpu >= last_cpu, f"clock regression in row {i}")
        if i < len(rows) - 1:
            require(now - last_ns >= INTERVAL_NS, f"early periodic sample in row {i}")
            require(now - start_ns < DURATION_NS, f"continued past deadline in row {i}")
        delta_units = units - last_units
        require(delta_units > 0, f"no completed work in row {i}")
        require(verified - last_verified == delta_units * RECORD_BYTES,
                f"incorrect verified byte count in row {i}")
        require(delta_units * TILE_BYTES <= compressed - last_compressed < verified - last_verified,
                f"unexpected compressed byte count in row {i}")
    return rows[-1][2]


def check_refusal(executable, output):
    original = output.read_bytes()
    result = run(executable, "1", output)
    require(result.returncode != 0 and result.stderr, "accepted an existing output file")
    require(output.read_bytes() == original, "modified an existing output file")

    missing = output.with_name("missing-directory") / "output.csv"
    result = run(executable, "1", missing)
    require(result.returncode != 0 and result.stderr, "ignored an output creation error")


def check_invalid_cli(executable, output):
    invalid_durations = ("", "0", "301", "-1", "1.5", " 1", "1s", "99999999999999999999")
    invalid_calls = [(), ("1",), ("1", output, "extra")]
    invalid_calls.extend((seconds, output) for seconds in invalid_durations)
    for args in invalid_calls:
        result = run(executable, *args)
        require(result.returncode != 0 and "usage:" in result.stderr,
                f"accepted invalid arguments {args!r}")
        require(not output.exists(), f"created an output for invalid arguments {args!r}")


def main():
    source = Path(__file__).resolve().with_name("verified_compress.c")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        executable = root / "verified_compress"
        subprocess.run(
            ["cc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", source, "-lz", "-o", executable],
            check=True,
            timeout=30,
        )

        output = root / "samples.csv"
        result = run(executable, "1", output)
        require(result.returncode == 0, f"verified_compress failed\n{result.stderr}")
        units = check_csv(output)
        summary = re.fullmatch(r"verified_compress version=1 zlibVersion=\S+ completed_units=(\d+)\n",
                               result.stderr)
        require(summary is not None and int(summary[1]) == units, "invalid stderr summary")
        check_refusal(executable, output)
        check_invalid_cli(executable, root / "invalid.csv")

    print("verified_compress CLI checks passed")


if __name__ == "__main__":
    main()

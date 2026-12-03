"""Server CPU occupancy diagnostic (Python stdlib).

  python3 occupancy.py sample OUTPUT SECONDS [--pid PID ...]
  python3 occupancy.py reduce RAW START_NS END_NS OUTPUT

Sample on the approved Linux boot, on CPU 0, for 1–220 seconds at 100 ms
intervals, ending by 2026-12-03 07:30 EST. OUTPUT must be a new file under
the approved occupancy directory, through directory components without
symlinks. The JSONL begins with server identity, topology, requested PIDs and
tick frequency, followed by bracketed snapshots.
CPU values use Linux /proc/stat field order. PID values are starttime, user
and system ticks. Failed reads carry an explicit status.

Reduce offline with a server CLOCK_MONOTONIC window in integer nanoseconds.
Use the first and last whole snapshots strictly inside the window and check
the intervening observations. Span and coverage use the CPU read midpoints.
Each PID fraction uses its own read midpoints. Fractions are CPU seconds per
elapsed second and process-wide fractions can exceed 1. CPU counters describe
activity on each logical CPU and cannot attribute kernel work to a service.
"""

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import signal
import sys
import time


APP_CPU = 4
OBSERVER_CPU = 0
BOOT_ID = "55c9e9ad-ad82-4822-b0e4-807c6e312591"
SERVER_DIR = Path("/users/jahnke/junction-dec02-stretch-329924/server")
OUTPUT_DIR = SERVER_DIR / "followup/occupancy"
NS = 10**9
PERIOD_NS = NS // 10
CUTOFF_NS = int(datetime(2026, 12, 3, 12, 30, tzinfo=timezone.utc).timestamp()) * NS
CPU_FIELDS = ("user", "nice", "system", "idle", "iowait", "irq", "softirq", "steal")
READ_FAILURES = ("missing", "read_error", "malformed")


def uint(value):
    return type(value) is int and 0 <= value < 2**64


def proc_uint(token):
    if not token.isdigit() or not uint(value := int(token)):
        raise ValueError("invalid proc counter")
    return value


def parse_cpu_stat(raw):
    cpus = {}
    for line in raw.splitlines():
        fields = line.split()
        match = re.fullmatch(rb"cpu([0-9]+)", fields[0]) if fields else None
        if match is None:
            continue
        cpu = str(proc_uint(match[1]))
        try:
            if cpu in cpus or len(fields) < 11:
                raise ValueError("incomplete or duplicate CPU row")
            cpus[cpu] = [proc_uint(field) for field in fields[1:11]]
        except ValueError:
            cpus[cpu] = None
    if not cpus:
        raise ValueError("missing per-CPU rows")
    return cpus


def parse_pid_stat(raw, pid):
    # comm may contain spaces, both kinds of parentheses, newlines and non-UTF-8.
    number, opening, rest = raw.partition(b" (")
    _, closing, tail = rest.rpartition(b") ")
    fields = tail.split()
    if not opening or not closing or number != str(pid).encode() or len(fields) < 20:
        raise ValueError("invalid process stat row")
    if len(fields[0]) != 1 or not fields[0].isalpha():
        raise ValueError("invalid process state")
    return [proc_uint(fields[index]) for index in (19, 11, 12)]


def parse_siblings(raw):
    cpus = set()
    for item in raw.strip().split(b","):
        lo, dash, hi = item.partition(b"-")
        first = proc_uint(lo)
        last = proc_uint(hi) if dash else first
        if last < first:
            raise ValueError("reversed CPU range")
        cpus.update(range(first, last + 1))
    if APP_CPU not in cpus:
        raise ValueError("topology does not include CPU 4")
    return sorted(cpus - {APP_CPU})


def read_record(path, parse):
    before = time.monotonic_ns()
    try:
        raw = path.read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return {"before_ns": before, "after_ns": time.monotonic_ns(), "status": "missing"}
    except OSError:
        return {"before_ns": before, "after_ns": time.monotonic_ns(), "status": "read_error"}
    record = {"before_ns": before, "after_ns": time.monotonic_ns()}
    try:
        record.update(status="ok", value=parse(raw))
    except ValueError:
        record["status"] = "malformed"
    return record


def new_sample_file(path):
    relative = path.absolute().relative_to(OUTPUT_DIR)
    if not relative.parts or ".." in relative.parts:
        raise ValueError("sample output must be a file under the occupancy directory")
    # Open each component relative to its validated parent before creating anything.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open("/", flags)
    try:
        for index, part in enumerate(OUTPUT_DIR.parts[1:] + relative.parts[:-1], 1):
            if index >= len(SERVER_DIR.parts):
                try:
                    os.mkdir(part, dir_fd=directory)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(relative.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o644, dir_fd=directory)
        return os.fdopen(fd, "wb", buffering=0)
    finally:
        os.close(directory)


class SamplingEnded(Exception):
    pass


def end_sampling(*_):
    raise SamplingEnded


def sample(path, seconds, pids):
    if not math.isfinite(seconds) or not 1 <= seconds <= 220:
        raise ValueError("SECONDS must be finite and in 1..220")
    if not sys.platform.startswith("linux"):
        raise ValueError("sampling requires Linux")
    duration_ns = round(seconds * NS)
    deadline = time.monotonic_ns() + duration_ns
    if time.time_ns() + duration_ns > CUTOFF_NS:
        raise ValueError("requested sampling duration exceeds the 2026-12-03 07:30 EST cutoff")
    pids = list(dict.fromkeys(pids))

    def guard():
        if time.monotonic_ns() >= deadline or time.time_ns() >= CUTOFF_NS:
            raise SamplingEnded

    def read(path, parse):
        guard()
        result = read_record(path, parse)
        guard()
        return result

    def emit(out, record):
        data = memoryview((json.dumps(record, separators=(",", ":")) + "\n").encode())
        while data:
            guard()
            written = out.write(data)
            if not written:
                raise OSError("sample output write made no progress")
            data = data[written:]

    previous_handler = signal.signal(signal.SIGALRM, end_sampling)
    count = 0
    try:
        signal.setitimer(signal.ITIMER_REAL, max(1, deadline - time.monotonic_ns()) / NS)
        boot = read(Path("/proc/sys/kernel/random/boot_id"), lambda raw: raw.strip().decode("ascii"))
        if boot.get("value") != BOOT_ID:
            raise ValueError("cannot verify the approved server boot")
        os.sched_setaffinity(0, {OBSERVER_CPU})
        topology = read(Path(f"/sys/devices/system/cpu/cpu{APP_CPU}/topology/thread_siblings_list"),
                        parse_siblings)
        if topology["status"] != "ok":
            raise ValueError("cannot read CPU 4 topology: " + topology["status"])
        hz = os.sysconf("SC_CLK_TCK")
        if hz <= 0:
            raise ValueError("invalid system clock tick frequency")
        guard()
        with new_sample_file(path) as out:
            emit(out, {"kind": "metadata", "role": "server", "boot_id": BOOT_ID, "hz": hz,
                       "application_cpu": APP_CPU, "observer_cpu": OBSERVER_CPU,
                       "siblings": topology["value"], "pids": pids,
                       "boot_read": boot, "topology_read": topology})
            scheduled = time.monotonic_ns()
            while True:
                guard()
                now = time.monotonic_ns()
                if now < scheduled:
                    time.sleep((min(scheduled, deadline) - now) / NS)
                    continue
                cpu = read(Path("/proc/stat"), parse_cpu_stat)
                processes = {
                    str(pid): read(Path(f"/proc/{pid}/stat"), lambda raw: parse_pid_stat(raw, pid))
                    for pid in pids
                }
                emit(out, {"kind": "snapshot", "before_ns": cpu["before_ns"],
                           "after_ns": time.monotonic_ns(), "cpu": cpu, "pids": processes})
                count += 1
                # Advance to the next grid point, skipping slots missed during I/O.
                scheduled += max(1, (time.monotonic_ns() - scheduled) // PERIOD_NS + 1) * PERIOD_NS
    except SamplingEnded:
        if not count:
            raise ValueError("sampling ended before the first complete snapshot") from None
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)


def bracket(record):
    before, after = record.get("before_ns"), record.get("after_ns")
    if not (uint(before) and uint(after) and before <= after):
        raise ValueError("invalid timestamp bracket")
    return before, after


def metadata_ok(meta):
    if not isinstance(meta, dict):
        return False
    if (meta.get("kind") != "metadata" or meta.get("role") != "server"
            or meta.get("boot_id") != BOOT_ID or meta.get("application_cpu") != APP_CPU
            or type(meta.get("observer_cpu")) is not int or meta["observer_cpu"] != OBSERVER_CPU
            or not uint(meta.get("hz")) or meta["hz"] == 0):
        return False
    for field, minimum in (("siblings", 0), ("pids", 1)):
        values = meta.get(field)
        if (not isinstance(values, list) or not all(uint(x) and x >= minimum for x in values)
                or len(set(values)) != len(values)):
            return False
    boot, topology = meta.get("boot_read"), meta.get("topology_read")
    if not isinstance(boot, dict) or not isinstance(topology, dict):
        return False
    try:
        if bracket(boot)[1] > bracket(topology)[0]:
            return False
    except ValueError:
        return False
    return (boot.get("status") == topology.get("status") == "ok" and
            boot.get("value") == BOOT_ID and topology.get("value") == meta["siblings"] and
            APP_CPU not in meta["siblings"])


def read_snapshots(stream, meta, start, end):
    previous = bracket(meta["topology_read"])
    selected, cpu_ids, issues = [], set(), set()
    requested = [str(pid) for pid in meta["pids"]]
    requested_set = set(requested)
    first_start = {}
    for line in stream:
        try:
            row = json.loads(line)
        except ValueError:
            issues.add("malformed_raw")
            continue
        if not isinstance(row, dict) or row.get("kind") != "snapshot":
            issues.add("malformed_raw")
            continue
        cpu = row.get("cpu")
        if isinstance(cpu, dict) and isinstance(cpu.get("value"), dict):
            cpu_ids.update(key for key in cpu["value"]
                           if re.fullmatch(r"0|[1-9][0-9]{0,19}", key))
        pids = row.get("pids")
        row["pids"] = pids if isinstance(pids, dict) else {}
        if row["pids"].keys() - requested_set:
            issues.add("malformed_raw")
        try:
            before, after = bracket(row)
            if previous is not None and (previous[0] >= before or previous[1] > before):
                raise ValueError("unordered snapshots")
            previous = before, after
            cursor = before
            for record in [cpu, *(row["pids"].get(pid) for pid in requested)]:
                if isinstance(record, dict):
                    lo, hi = bracket(record)
                    if not cursor <= lo <= hi <= after:
                        raise ValueError("unordered or uncontained read")
                    cursor = hi
        except ValueError:
            issues.add("invalid_timestamps")
            continue
        for pid in requested:
            status, ticks = counter_value(row["pids"].get(pid), None)
            if status == "ok":
                first_start.setdefault(pid, ticks[0])
        if start < before <= after < end:
            selected.append(row)
    return selected, cpu_ids, issues, first_start


def span_report(reads):
    if len(reads) < 2 or not all(isinstance(reads[i], dict) for i in (0, -1)):
        return None
    first, last = bracket(reads[0]), bracket(reads[-1])
    span = (sum(last) - sum(first)) / 2
    if span <= 0:
        return None
    return {"first_bracket_ns": first, "last_bracket_ns": last, "span_ns": span}


def counter_value(read, cpu):
    if read is None:
        return "missing", None
    if not isinstance(read, dict):
        return "malformed", None
    status = read.get("status")
    if status != "ok":
        return status if status in READ_FAILURES else "malformed", None
    ticks = read.get("value")
    width = 3
    if cpu is not None:
        width = 10
        if not isinstance(ticks, dict):
            return "malformed", None
        if cpu not in ticks:
            return "missing", None
        ticks = ticks[cpu]
    if not isinstance(ticks, list) or len(ticks) != width or not all(map(uint, ticks)):
        return "malformed", None
    if cpu is not None and (ticks[8] > ticks[0] or ticks[9] > ticks[1]):
        return "malformed", None
    return "ok", ticks


def summarize(reads, observed, hz, cpu=None, first_start=None):
    counts = Counter()
    issues = set()
    first = previous = None
    for read in reads:
        status, ticks = counter_value(read, cpu)
        counts[status] += 1
        if status != "ok":
            issues.add(status)
            continue
        if cpu is None:
            if (first_start is not None and ticks[0] != first_start) or (previous is not None and ticks[0] != previous[0]):
                issues.add("pid_reused")
            counters = ticks[1:]
        else:
            # Validate both original counters and the guest-exclusive counters.
            counters = [ticks[0] - ticks[8], ticks[1] - ticks[9], *ticks[2:]]
        if first is None:
            first = counters
        elif any(b < a for a, b in zip(last, counters)):
            issues.add("counter_reset_or_wrap")
        previous, last = ticks, counters

    times = fractions = None
    if observed is None:
        issues.add("undefined_span")
    if not issues:
        fields = ("user", "system", "total") if cpu is None else CPU_FIELDS
        delta = [b - a for a, b in zip(first, last)]
        if cpu is None:
            delta.append(sum(delta))
        times = {field: ticks / hz for field, ticks in zip(fields, delta)}
        fractions = {field: value * NS / observed["span_ns"] for field, value in times.items()}
    return {"status": "undefined" if issues else "ok", "issues": sorted(issues),
            "read_status_counts": dict(counts), "observed": observed, "cpu_seconds": times,
            "fraction": fractions}


def reduce(raw, start, end):
    result = {"status": "undefined", "window_ns": [start, end], "observed_span_ns": None,
              "window_coverage": None, "cpus": {}, "pids": {}}
    if not (uint(start) and uint(end) and start < end):
        return dict(result, issues=["invalid_window"])
    with raw.open("rb") as stream:
        try:
            meta = json.loads(stream.readline())
        except ValueError:
            meta = None
        if not metadata_ok(meta):
            return dict(result, issues=["invalid_metadata"])
        rows, cpu_ids, issues, starts = read_snapshots(stream, meta, start, end)

    cpu_reads = [row.get("cpu") for row in rows]
    timestamps_ok = not issues
    observed = span_report(cpu_reads) if timestamps_ok else None
    result.update(role=meta["role"], boot_id=meta["boot_id"], hz=meta["hz"],
                  application_cpu=APP_CPU, sibling_cpus=meta["siblings"], observer_cpu=OBSERVER_CPU,
                  snapshots_in_window=len(rows), observed=observed)
    if len(rows) < 2:
        issues.add("insufficient_snapshots")
    elif observed is None and timestamps_ok:
        issues.add("missing_cpu_span")
    if observed is not None:
        result["observed_span_ns"] = observed["span_ns"]
        result["window_coverage"] = observed["span_ns"] / (end - start)
    siblings = set(meta["siblings"])
    if not siblings:
        issues.add("missing_siblings")
    for cpu in sorted(cpu_ids | {str(n) for n in siblings | {APP_CPU}}, key=int):
        role = "application" if int(cpu) == APP_CPU else "sibling" if int(cpu) in siblings else "other"
        result["cpus"][cpu] = dict(summarize(cpu_reads, observed, meta["hz"], cpu), role=role)
    for pid in map(str, meta["pids"]):
        reads = [row["pids"].get(pid) for row in rows]
        span = span_report(reads) if timestamps_ok else None
        result["pids"][pid] = summarize(reads, span, meta["hz"], first_start=starts.get(pid))
    if any(r["status"] != "ok" for r in (*result["cpus"].values(), *result["pids"].values())):
        issues.add("incomplete_counters")
    status = "undefined" if observed is None else "degraded" if issues else "ok"
    return dict(result, status=status, issues=sorted(issues))


def positive_pid(text):
    pid = int(text)
    if not uint(pid) or not pid:
        raise argparse.ArgumentTypeError("PID must be a positive integer")
    return pid


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    sampler = commands.add_parser("sample")
    sampler.add_argument("output", type=Path)
    sampler.add_argument("seconds", type=float)
    sampler.add_argument("--pid", type=positive_pid, action="append", default=[])
    reducer = commands.add_parser("reduce")
    reducer.add_argument("raw", type=Path)
    reducer.add_argument("start_ns", type=int)
    reducer.add_argument("end_ns", type=int)
    reducer.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "sample":
            sample(args.output, args.seconds, args.pid)
        else:
            if args.output.exists() and args.output.samefile(args.raw):
                raise ValueError("reduction output must differ from raw input")
            result = reduce(args.raw, args.start_ns, args.end_ns)
            args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()

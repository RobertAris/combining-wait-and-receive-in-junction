#!/usr/bin/env python3
"""Open-loop TCP echo client using the compiled spin-poll phase engine."""

import argparse
from collections import Counter
from contextlib import ExitStack
import csv
import ctypes
import hashlib
import heapq
import json
import os
from pathlib import Path
import selectors

import echo_client


NS_PER_SECOND = echo_client.NS_PER_SECOND
MAX_CONNECTIONS = 256
MAX_PHASE_REQUESTS = 4_000_000
MAX_TOTAL_REQUESTS = 5_000_000
DEFAULT_LIBRARY = Path(__file__).resolve().with_name("libwrphase.so")

# Keep these layouts and the status order in sync with phase_engine.h.
class Row(ctypes.Structure):
    _fields_ = [
        ("release_ns", ctypes.c_uint64),
        ("send_ns", ctypes.c_uint64),
        ("complete_ns", ctypes.c_uint64),
        ("bytes_sent", ctypes.c_uint32),
        ("status", ctypes.c_uint32),
    ]


class PhaseStats(ctypes.Structure):
    _fields_ = [
        ("start_ns", ctypes.c_uint64),
        ("elapsed_ns", ctypes.c_uint64),
        ("thread_cpu_ns", ctypes.c_uint64),
        ("high_water", ctypes.c_uint32),
        ("error_connection", ctypes.c_int32),
        ("error_status", ctypes.c_int32),
        ("system_errno", ctypes.c_int32),
    ]


ROW_STATUSES = (
    "unscheduled", "ok", "overload", "timeout", "corrupt", "eof",
    "unexpected_data", "io_error", "aborted", "send_attempt_limit",
)


class Phase:
    def __init__(self, name, first, count):
        self.name = name
        self.first = first
        self.count = count
        self.stats = PhaseStats()
        self.result = None


def _status_name(status):
    if 0 <= status < len(ROW_STATUSES):
        return ROW_STATUSES[status]
    return "unknown_status"


def _bind_phase_engine(path):
    if ctypes.sizeof(Row) != 32 or ctypes.sizeof(PhaseStats) != 40:
        raise RuntimeError("unsupported phase_engine record layout")
    run_phase = ctypes.CDLL(str(path)).wr_run_phase
    run_phase.argtypes = [
        ctypes.POINTER(ctypes.c_int),  # ordered fds
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_uint64, ctypes.c_uint32, ctypes.c_uint64,
        ctypes.POINTER(Row), ctypes.POINTER(PhaseStats),
    ]
    run_phase.restype = ctypes.c_int
    return run_phase


def _library_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(64 << 10), b""):
            digest.update(block)
    return digest.hexdigest()


def _execute(args, run_phase, rows, phases):
    stage = "setup"
    try:
        with ExitStack() as stack:
            deadline_ns = echo_client.monotonic_ns() + echo_client.SETUP_TIMEOUT_SECONDS * NS_PER_SECOND
            sockets = echo_client._connect_all(
                args.host, args.port, args.registered, deadline_ns, stack,
            )
            echo_client._expect_control(sockets[0], 0, b"R", deadline_ns)
            selector = stack.enter_context(selectors.DefaultSelector())
            for index, sock in enumerate(sockets):
                sock.setblocking(False)
                selector.register(sock, selectors.EVENT_READ, echo_client.Connection(sock, index))

            fds = (ctypes.c_int * args.registered)(*(sock.fileno() for sock in sockets))
            drain_ns = max(1, int(args.drain_seconds * NS_PER_SECOND))
            for phase in phases:
                stage = phase.name
                # The engine anchors each phase on entry, after the preceding drain.
                phase_rows = ctypes.cast(
                    ctypes.byref(rows, phase.first * ctypes.sizeof(Row)), ctypes.POINTER(Row),
                )
                phase.result = run_phase(
                    fds, args.registered, args.active, args.size, args.rate, phase.first,
                    phase.count, drain_ns, phase_rows, ctypes.byref(phase.stats),
                )
                if phase.result != 0:
                    return []

            stage = "teardown"
            echo_client._finish(sockets, selector)
    except Exception as exc:
        return [f"{stage}: {type(exc).__name__}: {exc}"]
    return []


def _retain_tail(heap, value, capacity):
    if len(heap) < capacity:
        heapq.heappush(heap, value)
    elif value > heap[0]:
        heapq.heapreplace(heap, value)


def _p99_from_tail(heap, samples):
    if not samples:
        return None
    # ceil(0.99 * samples) from the bottom is floor(samples / 100) + 1 from the top.
    rank = samples // 100 + 1
    if rank == len(heap):
        return heap[0]
    heap.sort()
    return heap[-rank]


def _write_phase(writer, rows, phase, active, rate):
    status_counts = Counter()
    sent = 0
    latency_samples = 0
    latency_tail = []
    send_lag_tail = []
    tail_capacity = phase.count // 100 + 1
    stats = phase.stats
    origin = stats.start_ns
    for i in range(phase.count):
        index = phase.first + i
        row = rows[index]
        intended_ns = origin + i * NS_PER_SECOND // rate if origin else None
        release_ns = row.release_ns or None
        send_ns = row.send_ns or None
        complete_ns = row.complete_ns or None
        send_lag_ns = send_ns - intended_ns if send_ns is not None and origin else None
        latency_ns = complete_ns - intended_ns if complete_ns is not None and origin else None
        status = _status_name(row.status)
        status_counts[status] += 1
        if send_ns is not None:
            sent += 1
        if send_lag_ns is not None:
            _retain_tail(send_lag_tail, send_lag_ns, tail_capacity)
        if status == "ok" and latency_ns is not None:
            _retain_tail(latency_tail, latency_ns, tail_capacity)
            latency_samples += 1
        writer.writerow((
            index, phase.name, i % active, intended_ns, send_ns, complete_ns,
            send_lag_ns, latency_ns, row.bytes_sent, status, release_ns,
        ))

    validated = status_counts["ok"]
    # A successful empty warm-up can have a zero start clock, with zero metrics.
    has_metrics = bool(origin) or phase.result == 0
    elapsed_ns = stats.elapsed_ns if has_metrics else None
    return {
        "requested": phase.count,
        "sent": sent,
        "validated": validated,
        "status_counts": dict(status_counts),
        "elapsed_ns": elapsed_ns,
        "completed_per_second": validated * NS_PER_SECOND / elapsed_ns if elapsed_ns else None,
        "latency_p99_ns": _p99_from_tail(latency_tail, latency_samples),
        "send_lag_p99_ns": _p99_from_tail(send_lag_tail, sent if origin else 0),
        "thread_cpu_ns": stats.thread_cpu_ns if has_metrics else None,
        "max_outstanding_per_connection": stats.high_water if has_metrics else None,
    }


def _phase_error(phase, summary):
    if phase.result is None:
        return None
    if phase.result == 0:
        if summary["validated"] != phase.count:
            return f"{phase.name}: native phase reported success with unvalidated rows"
        return None
    if phase.result == -1:
        return f"{phase.name}: native phase rejected its arguments"

    stats = phase.stats
    location = phase.name
    if stats.error_status and stats.error_connection >= 0:
        location += f" connection {stats.error_connection}"
    status = _status_name(stats.error_status)
    message = f"{location}: native phase failed (return code {phase.result}"
    if stats.error_status:
        message += f", {status}"
    overloads = summary["status_counts"].get("overload", 0)
    if overloads:
        message += f", {overloads} overload rows"
    if stats.system_errno:
        message += f", errno {stats.system_errno}: {os.strerror(stats.system_errno)}"
    return message + ")"


def _validate(args):
    if not args.host.strip():
        raise ValueError("host must be nonempty")
    if not 1 <= args.port <= 65535:
        raise ValueError("port must be between 1 and 65535")
    if not 1 <= args.registered <= MAX_CONNECTIONS:
        raise ValueError(f"registered must be between 1 and {MAX_CONNECTIONS}")
    if not 1 <= args.active <= args.registered:
        raise ValueError("active must be between 1 and registered")
    if not 1 <= args.rate <= NS_PER_SECOND:
        raise ValueError(f"rate must be between 1 and {NS_PER_SECOND}")
    if not 0 <= args.warmup <= MAX_PHASE_REQUESTS or not 1 <= args.count <= MAX_PHASE_REQUESTS:
        raise ValueError(f"warmup must be nonnegative, count must be positive, and each must be at most {MAX_PHASE_REQUESTS}")
    if args.warmup + args.count > MAX_TOTAL_REQUESTS:
        raise ValueError(f"warmup and count together must be at most {MAX_TOTAL_REQUESTS}")
    if not 0 < args.drain_seconds <= 3600:
        raise ValueError("drain seconds must be positive and at most 3600")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--registered", type=int, required=True)
    parser.add_argument("--active", type=int, required=True)
    parser.add_argument("--size", type=int, choices=(64, 4096), required=True)
    parser.add_argument("--rate", type=int, required=True, help="intended requests per second")
    parser.add_argument("--warmup", type=int, required=True, help="warm-up request count")
    parser.add_argument("--count", type=int, required=True, help="measured request count")
    parser.add_argument("--drain-seconds", type=float, required=True,
                        help="time allowed after the last intended arrival in each phase")
    parser.add_argument("--pacing", choices=("spin",), default="spin")
    parser.add_argument("--output", type=Path, required=True, help="new run directory")
    parser.add_argument("--library", type=Path, default=DEFAULT_LIBRARY, metavar="FILE",
                        help="compiled phase engine (default: libwrphase.so beside this script)")
    args = parser.parse_args(argv)
    try:
        _validate(args)
        args.output.mkdir()
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    library = args.library.absolute()
    config = vars(args).copy()
    del config["output"]
    config.update(generator="c-poll-v1", library=str(library), library_sha256=None,
                  setup_timeout_seconds=echo_client.SETUP_TIMEOUT_SECONDS,
                  teardown_timeout_seconds=echo_client.TEARDOWN_TIMEOUT_SECONDS,
                  max_outstanding_bytes_per_connection=echo_client.MAX_OUTSTANDING_BYTES,
                  max_send_attempts_per_request=args.size + echo_client.SEND_RETRY_ALLOWANCE)
    phases = (Phase("warmup", 0, args.warmup), Phase("measure", args.warmup, args.count))
    rows = (Row * (args.warmup + args.count))()
    try:
        config["library_sha256"] = _library_sha256(library)
        run_phase = _bind_phase_engine(library)
    except (OSError, AttributeError, RuntimeError, ValueError) as exc:
        errors = [f"setup: loading native phase engine {library}: {exc}"]
    else:
        errors = _execute(args, run_phase, rows, phases)

    phase_summaries = {}
    with (args.output / "requests.csv").open("x", newline="", encoding="utf-8") as output:
        writer = csv.writer(output)
        writer.writerow(echo_client.REQUEST_FIELDS)
        for phase in phases:
            summary = _write_phase(writer, rows, phase, args.active, args.rate)
            phase_summaries[phase.name] = summary
            error = _phase_error(phase, summary)
            if error is not None:
                errors.append(error)
    complete = not errors and all(
        phase["validated"] == phase["requested"] for phase in phase_summaries.values()
    )
    summary = dict(complete=complete, config=config, phases=phase_summaries, errors=errors)
    with (args.output / "summary.json").open("x", encoding="utf-8") as output:
        json.dump(summary, output, indent=2)
        output.write("\n")
    return 0 if complete else 1


if __name__ == "__main__":
    raise SystemExit(main())

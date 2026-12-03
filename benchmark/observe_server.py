#!/usr/bin/env python3
"""Observe the host CPU counters of a local Linux echo runtime and iokernel."""

import argparse
from array import array
from collections.abc import Mapping
from contextlib import ExitStack
import fcntl
import json
import math
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import termios
import time


MAX_TIMEOUT_SECONDS = 3600
POLL_SECONDS = 0.05
EXIT_DRAIN_SECONDS = 1.0
TERM_GRACE_SECONDS = 0.5
KILL_GRACE_SECONDS = 1.0
READ_BYTES = 64 * 1024
MAX_MARKER_BYTES = 64
MARKER_ORDER = ("LISTENING", "MEASURE_START", "MEASURE_END")
SAMPLE_NAMES = ("readiness", "start", "end")
IDENTITY_FIELDS = ("pid", "tgid", "starttime", "exe")
TRACE_FIELDS = ("pid", "starttime", "utime", "stime")
UNSIGNED = re.compile(r"[0-9]+")
SIGNED = re.compile(r"-?[0-9]+")


class ObservationError(Exception):
    """The run cannot provide valid host CPU deltas."""


def _parse_proc_stat(line):
    # comm can contain whitespace, newlines, and parentheses. The numeric
    # fields after the state cannot contain a closing parenthesis.
    pid, opening, body = line.partition(" (")
    comm, closing, tail = body.rpartition(") ")
    fields = (tail[:-1] if tail.endswith("\n") else tail).split(" ")
    if (not opening or not closing or not UNSIGNED.fullmatch(pid)
            or len(fields) < 20 or fields[0] not in tuple("RSDZTtXxKWPI")
            or any(not SIGNED.fullmatch(field) for field in fields[1:])):
        raise ValueError("malformed /proc stat record")
    if int(pid) <= 0 or any(
        not UNSIGNED.fullmatch(fields[index - 3]) for index in (14, 15, 22)
    ):
        raise ValueError("invalid PID or unsigned /proc stat counter")
    sample = {
        "pid": int(pid),
        "comm": comm,
        "utime": int(fields[14 - 3]),
        "stime": int(fields[15 - 3]),
        "starttime": int(fields[22 - 3]),
    }
    return sample, fields[0]


def parse_proc_stat(line):
    """Return PID, comm, and raw Linux stat fields 14, 15, and 22."""
    sample, _ = _parse_proc_stat(line)
    return sample


def delta_cpu_ns(first, last, ticks):
    """Convert the sum of user and system tick deltas to integer nanoseconds."""
    if type(ticks) is not int or ticks <= 0:
        raise ValueError("CLK_TCK must be a positive integer")
    for sample in (first, last):
        if not isinstance(sample, Mapping):
            raise ValueError("expected a mapping of sample fields")
        for field in ("pid", "starttime", "utime", "stime"):
            value = sample.get(field)
            if type(value) is not int or value < (1 if field == "pid" else 0):
                raise ValueError(f"invalid sample field {field}")
    if (first["pid"], first["starttime"]) != (last["pid"], last["starttime"]):
        raise ValueError("PID or starttime changed between samples")
    user = last["utime"] - first["utime"]
    system = last["stime"] - first["stime"]
    if user < 0 or system < 0:
        raise ValueError("CPU counters moved backwards")
    return (user + system) * 1_000_000_000 // ticks


def executable_identity(info):
    return {"device": info.st_dev, "inode": info.st_ino}


class ProcessSource:
    def __init__(self, stack, pid, expected_executable):
        self.pid = pid
        self.expected_executable = expected_executable
        # Relative lookups on an open proc directory cannot follow a reused PID.
        self.directory = os.open(f"/proc/{pid}", os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, self.directory)

    def sample(self, result, previous, allow_zombie, ticks):
        if previous is None:
            fd = os.open("status", os.O_RDONLY, dir_fd=self.directory)
            with os.fdopen(fd, "rb") as status:
                tgid = next((int(line.split()[1]) for line in status
                             if line.startswith(b"Tgid:")), None)
            result["tgid"] = tgid
            if tgid != self.pid:
                raise ValueError(f"expected a process leader, observed Tgid {tgid}")
        try:
            image = executable_identity(os.stat("exe", dir_fd=self.directory))
        except FileNotFoundError:
            image = None

        result["exe"] = image
        result["stat_read_before_ns"] = time.monotonic_ns()
        try:
            fd = os.open("stat", os.O_RDONLY, dir_fd=self.directory)
            with os.fdopen(fd, "rb") as source:
                raw = source.read(4097)
        finally:
            result["stat_read_after_ns"] = time.monotonic_ns()
        if len(raw) > 4096 or not raw.endswith(b"\n"):
            raise ValueError("truncated or oversized /proc stat record")
        counters, state = _parse_proc_stat(os.fsdecode(raw))
        result.update(counters, state=state)
        if result["pid"] != self.pid:
            raise ValueError(f"stat reported unexpected PID {result['pid']}")
        if state in ("X", "x") or (state == "Z" and not allow_zombie):
            raise ValueError(f"process is dead (state {state})")
        if image != self.expected_executable and not (
            image is None and state == "Z" and allow_zombie
        ):
            raise ValueError(
                f"executable identity {image!r} differs from {self.expected_executable!r}"
            )
        if previous is not None:
            delta_cpu_ns(previous, result, ticks)


class CpuTrace:
    def __init__(self, stream, period_ms):
        self.stream = stream
        self.period = period_ms / 1000
        self.previous = {}
        self.next_sample_at = None

    def record(self, samples, *, final=False):
        row = {
            "monotonic_before_ns": samples["runtime"]["stat_read_before_ns"],
            "monotonic_after_ns": samples["iokernel"]["stat_read_after_ns"],
        }
        for name, sample in samples.items():
            row[name] = {field: sample[field] for field in TRACE_FIELDS}
        try:
            self.stream.write(json.dumps(row, separators=(",", ":")) + "\n")
        except OSError as exc:
            raise ObservationError(f"writing cpu-trace.jsonl: {exc}") from exc
        self.previous = samples
        # Schedule from completed work so a slow read or writer cannot cause
        # a burst of samples for missed periods.
        self.next_sample_at = None if final else time.monotonic() + self.period


class Protocol:
    def __init__(self, report, sources, pending_bytes, output, trace):
        self.report = report
        self.sources = sources
        self.pending_bytes = pending_bytes
        self.output = output
        self.trace = trace
        self.index = 0
        self.bytes_read = 0
        self.line_offset = 0
        self.partial = b""
        self.partial_read = None
        self.overlong = False

    def feed(self, data, before_ns, after_ns):
        read_bounds = (before_ns, after_ns)
        offset = self.bytes_read
        self.bytes_read += len(data)
        fragments = data.split(b"\n")
        tail = fragments.pop()
        for fragment in fragments:
            if not self.overlong:
                self.line(
                    self.partial + fragment, self.partial_read or read_bounds, read_bounds,
                    self.line_offset,
                )
                if self.report["errors"]:
                    return
            offset += len(fragment) + 1
            self.line_offset = offset
            self.partial = b""
            self.partial_read = None
            self.overlong = False
        tail = self.partial + tail
        self.overlong = self.overlong or len(tail) > MAX_MARKER_BYTES
        self.partial = b"" if self.overlong else tail
        self.partial_read = (self.partial_read or read_bounds) if self.partial else None

    def line(self, line, first_read, last_read, offset):
        if len(line) > MAX_MARKER_BYTES:
            return
        port = re.fullmatch(rb"LISTENING ([0-9]+)", line)
        if port:
            marker = "LISTENING"
        elif line in (b"MEASURE_START", b"MEASURE_END"):
            marker = line.decode("ascii")
        else:
            return
        self.report["markers"].append({
            "line": line.decode("ascii"),
            "pipe_offset": offset,
            "first_pipe_read_before_ns": first_read[0],
            "first_pipe_read_after_ns": first_read[1],
            "pipe_read_before_ns": last_read[0],
            "pipe_read_after_ns": last_read[1],
        })
        index = self.index
        expected = MARKER_ORDER[index] if index < len(MARKER_ORDER) else "EOF"
        if marker != expected:
            self.report["errors"].append(f"unexpected marker {marker}, expected {expected}")
            return
        if port and not 1 <= int(port[1]) <= 65535:
            self.report["errors"].append(f"invalid LISTENING port {port[1].decode('ascii')}")
            return
        self.index += 1
        stage = SAMPLE_NAMES[index]
        if stage == "end":
            cutoff = self.report["start_pipe_boundary"]["pipe_offset_exclusive"]
            if offset < cutoff:
                self.report["errors"].append(
                    f"missed MEASURE_START sample: MEASURE_END began at pipe byte {offset}, "
                    f"before the START pipe boundary at byte {cutoff}"
                )
        samples = self.report["samples"][stage]
        previous = self.report["samples"][SAMPLE_NAMES[index - 1]] if index else {}
        if self.trace is not None:
            previous = self.trace.previous
        self.sample(stage, samples, previous)

        if stage == "start" and not self.report["errors"]:
            # This observer is the sole reader. Include the entire current
            # read, even fragments that have yet to reach the line parser.
            before_ns = time.monotonic_ns()
            pending = self.pending_bytes()
            after_ns = time.monotonic_ns()
            self.report["start_pipe_boundary"] = {
                "ioctl_before_ns": before_ns,
                "ioctl_after_ns": after_ns,
                "bytes_read": self.bytes_read,
                "pending_bytes": pending,
                "pipe_offset_exclusive": self.bytes_read + pending,
            }

        if self.report["errors"]:
            return
        if stage == "readiness":
            identities = {
                name: {field: sample[field] for field in IDENTITY_FIELDS}
                for name, sample in samples.items()
            }
            # Capture writes LISTENING to server.log only after processing it.
            publish(self.output, "processes.json", identities)
        if self.trace is not None:
            self.trace.record(samples, final=stage == "end")

    def sample(self, stage, samples, previous):
        allow_runtime_zombie = stage == "end" or (
            stage == "trace" and self.index == len(MARKER_ORDER) - 1
        )
        for name, process in self.sources.items():
            result = {"pid": process.pid}
            samples[name] = result
            try:
                process.sample(
                    result, previous.get(name), name == "runtime" and allow_runtime_zombie,
                    self.report["clock_ticks_per_second"],
                )
            except (OSError, ValueError) as exc:
                self.report["errors"].append(f"{stage} {name} PID {process.pid}: {exc}")

    def sample_trace(self):
        samples = {}
        self.sample("trace", samples, self.trace.previous)
        if self.report["errors"]:
            return
        if samples["runtime"]["state"] == "Z":
            # The runtime can exit after waitid with END still queued. Keep
            # these validated counters as a lower bound for the END sample.
            self.trace.previous = samples
            self.trace.next_sample_at = None
            return
        self.trace.record(samples)

    def finish(self):
        if self.partial or self.overlong:
            self.report["errors"].append("truncated server output: final line has no newline")
        if self.index != len(MARKER_ORDER):
            missing = ", ".join(MARKER_ORDER[self.index:])
            self.report["errors"].append(f"missing protocol markers: {missing}")


class Capture:
    def __init__(self, stream, log):
        self.fd = stream.fileno()
        self.log = log
        self.eof = False
        os.set_blocking(self.fd, False)
        self.poller = select.poll()
        self.poller.register(self.fd, select.POLLIN)

    def pending_bytes(self):
        count = array("i", [0])
        try:
            fcntl.ioctl(self.fd, termios.FIONREAD, count)
        except OSError as exc:
            raise ObservationError(f"checking pending pipe bytes at START: {exc}") from exc
        if count[0] < 0:
            raise ObservationError("negative pending pipe byte count at START")
        return count[0]

    def pump(self, deadline, protocol=None):
        delay = min(POLL_SECONDS, max(0, deadline - time.monotonic()))
        if self.eof:
            time.sleep(delay)
            return
        if not self.poller.poll(math.ceil(delay * 1000)):
            return
        before_ns = time.monotonic_ns()
        try:
            data = os.read(self.fd, READ_BYTES)
        except BlockingIOError:
            return
        after_ns = time.monotonic_ns()
        if not data:
            self.eof = True
            return
        try:
            if protocol is not None:
                protocol.feed(data, before_ns, after_ns)
        finally:
            # The raw file is unbuffered, so the launcher sees the exact
            # LISTENING line after the observer processes it.
            if self.log is not None:
                try:
                    remaining = memoryview(data)
                    while remaining:
                        written = self.log.write(remaining)
                        if not written:
                            raise OSError("short write")
                        remaining = remaining[written:]
                except OSError as exc:
                    self.log = None
                    raise ObservationError(f"writing server.log: {exc}") from exc


def watch(child, capture, protocol, deadline, received_signal):
    drain_deadline = None
    while not protocol.report["errors"] and received_signal() is None:
        now = time.monotonic()
        if now >= deadline:
            raise ObservationError("run timeout expired")
        if drain_deadline is None:
            # Leave the leader waitable until after sampling and group cleanup.
            # Its reserved PID prevents the owned PGID from being recycled.
            exited = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if exited is not None:
                drain_deadline = now + EXIT_DRAIN_SECONDS
        if drain_deadline is not None:
            if capture.eof:
                protocol.finish()
                return
            if now >= drain_deadline:
                raise ObservationError("runtime exited but its output pipe remained open")
        pump_deadline = min(deadline, drain_deadline or deadline)
        trace = protocol.trace
        if drain_deadline is None and trace is not None and trace.next_sample_at is not None:
            if now >= trace.next_sample_at:
                protocol.sample_trace()
                if protocol.report["errors"] or received_signal() is not None:
                    return
            if trace.next_sample_at is not None:
                pump_deadline = min(pump_deadline, trace.next_sample_at)
        # One bounded pipe read per iteration, with timed work checked even
        # when the runtime keeps the pipe continuously readable.
        capture.pump(pump_deadline, protocol)


def cleanup(child, capture, report):
    errors = report["errors"]
    # The child was launched in a new session. Signal only that group's PGID,
    # keeping the unreaped leader as an anchor even if descendants hold the pipe.
    stages = [(signal.SIGKILL, KILL_GRACE_SECONDS)]
    if errors:
        stages.insert(0, (signal.SIGTERM, TERM_GRACE_SECONDS))
    for sig, grace in stages:
        try:
            os.killpg(child.pid, sig)
        except ProcessLookupError:
            pass
        except OSError as exc:
            errors.append(f"{sig.name} to owned process group {child.pid}: {exc}")
        until = time.monotonic() + grace
        try:
            while capture is not None and not capture.eof and time.monotonic() < until:
                capture.pump(until)
        except (OSError, ObservationError) as exc:
            errors.append(f"draining server output during cleanup: {exc}")
        if sig == signal.SIGTERM:
            time.sleep(max(0, until - time.monotonic()))
    if capture is None or not capture.eof:
        errors.append("server.log could not be drained to EOF")
    try:
        report["returncode"] = child.wait(timeout=max(0, until - time.monotonic()))
    except (OSError, subprocess.TimeoutExpired) as exc:
        errors.append(f"reaping runtime PID {child.pid}: {exc}")
    if report["returncode"] not in (None, 0):
        errors.append(f"runtime exited with return code {report['returncode']}")


def observe(args, report, received_signal):
    errors = report["errors"]
    child = None
    capture = None
    with ExitStack() as stack:
        log = None
        trace_stream = None
        try:
            log = stack.enter_context((args.output / "server.log").open("xb", buffering=0))
            trace = None
            if args.trace_period_ms is not None:
                trace_stream = stack.enter_context(
                    (args.output / "cpu-trace.jsonl").open("x", encoding="utf-8", buffering=1)
                )
                trace = CpuTrace(trace_stream, args.trace_period_ms)
            report["clock_ticks_per_second"] = os.sysconf("SC_CLK_TCK")
            if report["clock_ticks_per_second"] <= 0:
                raise ObservationError("invalid SC_CLK_TCK")
            expected = {
                "runtime": executable_identity(os.stat(args.command[0])),
                "iokernel": executable_identity(os.stat(args.network_exe)),
            }
            report["expected_executables"] = expected
            iokernel = ProcessSource(stack, args.network_pid, expected["iokernel"])
            if received_signal() is not None:
                return
            deadline = time.monotonic() + args.timeout
            child = subprocess.Popen(
                args.command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, start_new_session=True,
            )
            report["runtime_pid"] = child.pid
            stack.enter_context(child.stdout)
            capture = Capture(child.stdout, log)
            runtime = ProcessSource(stack, child.pid, expected["runtime"])
            protocol = Protocol(
                report, {"runtime": runtime, "iokernel": iokernel}, capture.pending_bytes,
                args.output, trace,
            )
            watch(child, capture, protocol, deadline, received_signal)
        except (OSError, ValueError, ObservationError) as exc:
            operation = "starting observer/runtime" if child is None else "observing runtime"
            errors.append(f"{operation}: {exc}")
        finally:
            if received_signal() is not None:
                errors.append(f"observer received {received_signal().name}")
            if child is not None:
                cleanup(child, capture, report)
            if log is not None:
                try:
                    os.fsync(log.fileno())
                    report["log_complete"] = (
                        capture is not None and capture.eof and capture.log is not None
                    )
                except OSError as exc:
                    errors.append(f"syncing server.log: {exc}")
            if trace_stream is not None:
                try:
                    os.fsync(trace_stream.fileno())
                except OSError as exc:
                    errors.append(f"syncing cpu-trace.jsonl: {exc}")


def publish(output, name, document):
    temporary = output / f".{name}.tmp"
    stream = temporary.open("x", encoding="utf-8")
    try:
        with stream:
            json.dump(document, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        # The output directory was created exclusively for this run.
        temporary.replace(output / name)
    except OSError:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description=__doc__,
        usage="%(prog)s --output NEWDIR --network-pid PID --network-exe PATH "
              "--timeout SECONDS [--trace-period-ms N] -- /absolute/runtime [args...]",
        allow_abbrev=False,
    )
    parser.add_argument("--output", type=Path, required=True, help="new evidence directory")
    parser.add_argument("--network-pid", type=int, required=True, help="existing iokernel PID")
    parser.add_argument("--network-exe", required=True, help="absolute path to the iokernel executable")
    parser.add_argument("--timeout", type=float, required=True,
                        help=f"run timeout in seconds (0 < timeout <= {MAX_TIMEOUT_SECONDS})")
    parser.add_argument("--trace-period-ms", type=int, metavar="N",
                        help="stream CLOCK_MONOTONIC process tick samples every N ms (20..1000)")
    if "--" in argv:
        separator = argv.index("--")
        options, command = argv[:separator], argv[separator + 1:]
    else:
        options, command = argv, []
    args = parser.parse_args(options)
    if not command or not os.path.isabs(command[0]):
        parser.error("supply an absolute runtime command after --")
    if not os.path.isabs(args.network_exe) or args.network_pid <= 0:
        parser.error("supply an absolute --network-exe path and positive --network-pid")
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= MAX_TIMEOUT_SECONDS:
        parser.error(f"--timeout must be finite and in (0, {MAX_TIMEOUT_SECONDS}] seconds")
    if args.trace_period_ms is not None and not 20 <= args.trace_period_ms <= 1000:
        parser.error("--trace-period-ms must be an integer in [20, 1000]")
    args.command = command
    return args


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if sys.platform != "linux":
        print("observe_server: Linux /proc is required", file=sys.stderr)
        return 1
    try:
        args.output.mkdir()
    except OSError as exc:
        print(f"observe_server: creating output directory: {exc}", file=sys.stderr)
        return 1

    report = {
        "complete": False,
        "errors": [],
        "command": args.command,
        "returncode": None,
        "runtime_pid": None,
        "network_pid": args.network_pid,
        "network_exe": args.network_exe,
        "timeout_seconds": args.timeout,
        "clock_ticks_per_second": None,
        "runtime_cpu_ns": None,
        "iokernel_cpu_ns": None,
        "log_complete": False,
        "markers": [],
        "start_pipe_boundary": None,
        "samples": {stage: {} for stage in SAMPLE_NAMES},
        "timing": (
            "CLOCK_MONOTONIC nanosecond bounds bracket observer pipe and stat reads. "
            "Marker bounds record the first bytes and the newline-completing read. "
            "The START pipe boundary includes bytes read or pending at the post-sample "
            "FIONREAD snapshot. "
            "Pipe buffering and scheduling can delay marker observation, and the "
            "two process samples are sequential. The markers bracket the guest "
            "measurement protocol. The observed host intervals can overlap guest "
            "CPU accounting and have uncertain alignment with it."
        ),
    }
    if args.trace_period_ms is not None:
        report.update(trace_period_ms=args.trace_period_ms, trace_complete=False)
    caught = None

    def on_signal(signum, _frame):
        nonlocal caught
        if caught is None:
            caught = signal.Signals(signum)

    with ExitStack() as stack:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
            stack.callback(signal.signal, sig, signal.signal(sig, on_signal))
        # An inherited SIG_IGN would auto-reap the child and release its PID
        # before group cleanup. Ensure the supervisor can hold it waitable.
        stack.callback(signal.signal, signal.SIGCHLD, signal.signal(signal.SIGCHLD, signal.SIG_DFL))
        try:
            observe(args, report, lambda: caught)
        except OSError as exc:
            report["errors"].append(f"closing observation resources: {exc}")
        if caught is not None:
            message = f"observer received {caught.name}"
            if message not in report["errors"]:
                report["errors"].append(message)
        if not report["errors"]:
            start, end = report["samples"]["start"], report["samples"]["end"]
            for name in ("runtime", "iokernel"):
                report[f"{name}_cpu_ns"] = delta_cpu_ns(
                    start[name], end[name], report["clock_ticks_per_second"]
                )
            report["complete"] = True
            if args.trace_period_ms is not None:
                report["trace_complete"] = True
        try:
            publish(args.output, "host.json", report)
        except OSError as exc:
            report["errors"].append(f"publishing host.json: {exc}")
            report["complete"] = False
            report["runtime_cpu_ns"] = None
            report["iokernel_cpu_ns"] = None
    for error in report["errors"]:
        print(f"observe_server: {error}", file=sys.stderr)
    return 0 if report["complete"] else 1


if __name__ == "__main__":
    sys.exit(main())

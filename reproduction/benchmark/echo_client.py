#!/usr/bin/env python3
"""Open-loop client for the two-node TCP echo pilot."""

import argparse
from collections import Counter, deque
from contextlib import ExitStack
import csv
from fractions import Fraction
import json
from pathlib import Path
import queue
import selectors
import socket
import threading
from time import monotonic_ns, thread_time_ns


NS_PER_SECOND = 1_000_000_000
SETUP_TIMEOUT_SECONDS = 10
TEARDOWN_TIMEOUT_SECONDS = 10
MAX_CONNECTIONS = 512
MAX_REQUESTS = 1_000_000
MAX_OUTSTANDING_BYTES = 1 << 20  # Per connection, including queued sends.
ARRIVAL_BATCH = 256
SEND_BATCH = 16
SEND_RETRY_ALLOWANCE = 256  # Extra attempts beyond the worst case of one byte per send.
READ_BYTES = 64 << 10
PACING_MODES = ("spin", "selector")

REQUEST_FIELDS = (
    "index", "phase", "connection", "intended_ns", "send_ns", "complete_ns",
    "send_lag_ns", "latency_ns", "bytes_sent", "status", "release_ns",
)


class PeerError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Connection:
    def __init__(self, sock, index):
        self.sock = sock
        self.index = index
        self.pending = deque()
        self.in_flight = deque()
        self.frame = None
        self.send_attempts = 0
        self.received = 0

    def send(self, size, deadline_ns):
        attempt_limit = size + SEND_RETRY_ALLOWANCE
        for _ in range(SEND_BATCH):
            if not self.pending or monotonic_ns() >= deadline_ns:
                break
            row = self.pending[0]
            if self.frame is None:
                index = row["index"]
                self.frame = index.to_bytes(8, "big") + bytes([index & 0xff]) * (size - 8)
            self.send_attempts += 1
            try:
                sent = self.sock.send(self.frame[row["bytes_sent"]:])
            except (BlockingIOError, InterruptedError):
                sent = None
            if sent == 0:
                raise PeerError("io_error", "socket send returned zero")
            if sent is not None:
                row["bytes_sent"] += sent
            if row["bytes_sent"] == size:
                row["send_ns"] = monotonic_ns()
                row["send_lag_ns"] = row["send_ns"] - row["intended_ns"]
                self.in_flight.append((self.pending.popleft(), self.frame))
                self.frame = None
                self.send_attempts = 0
            elif self.send_attempts == attempt_limit:
                raise PeerError("send_attempt_limit",
                                f"send attempt limit ({attempt_limit}) reached for request {row['index']}")
            if sent is None:
                break

    def receive(self, size, deadline_ns):
        try:
            data = self.sock.recv(READ_BYTES)
        except (BlockingIOError, InterruptedError):
            return
        received_ns = monotonic_ns()
        if received_ns >= deadline_ns:
            raise PeerError("timeout", "read crossed the phase drain deadline")
        if not data:
            raise PeerError("eof", "peer closed its send side")
        offset = 0
        while offset < len(data):
            if not self.in_flight:
                raise PeerError("unexpected_data", "received bytes with no echo expected")
            row, frame = self.in_flight[0]
            length = min(len(data) - offset, size - self.received)
            end = self.received + length
            if data[offset:offset + length] != frame[self.received:end]:
                row["status"] = "corrupt"
                raise PeerError("aborted", f"echo does not match request {row['index']}")
            offset += length
            self.received = end
            if end == size:
                self.in_flight.popleft()
                self.received = 0
                row["complete_ns"] = received_ns
                row["latency_ns"] = received_ns - row["intended_ns"]
                row["status"] = "ok"


def _validate(registered, active, size, rate, warmup, count, drain_seconds):
    if not 1 <= registered <= MAX_CONNECTIONS:
        raise ValueError(f"registered must be between 1 and {MAX_CONNECTIONS}")
    if type(active) is not int or not 1 <= active <= registered:
        raise ValueError("active must be between 1 and registered")
    if type(size) is not int or size not in (64, 4096):
        raise ValueError("size must be 64 or 4096")
    if not 0 < rate <= NS_PER_SECOND:
        raise ValueError(f"rate must be positive and at most {NS_PER_SECOND}")
    if type(warmup) is not int or type(count) is not int or warmup < 0 or count < 1:
        raise ValueError("warmup must be nonnegative and count must be positive")
    if warmup + count > MAX_REQUESTS:
        raise ValueError(f"warmup and count together must be at most {MAX_REQUESTS}")
    if not 0 < drain_seconds <= 3600:
        raise ValueError("drain seconds must be positive and at most 3600")


def _new_rows(active, warmup, count):
    return [
        dict(index=first + i, phase=phase, connection=i % active,
             intended_ns=None, send_ns=None, complete_ns=None, send_lag_ns=None,
             latency_ns=None, bytes_sent=0, status="unscheduled", release_ns=None)
        for phase, first, length in (("warmup", 0, warmup), ("measure", warmup, count))
        for i in range(length)
    ]


def _poll_connection(selector, connection, events, size, deadline_ns):
    if events & selectors.EVENT_READ:
        connection.receive(size, deadline_ns)
    if events & selectors.EVENT_WRITE:
        connection.send(size, deadline_ns)
        if not connection.pending:
            selector.modify(connection.sock, selectors.EVENT_READ, connection)


def _run_phase(selector, connections, rows, offsets, size, drain_ns, errors, *, pacing):
    if not rows:
        return dict(elapsed_ns=0, thread_cpu_ns=0, max_outstanding_per_connection=0)

    # Anchor the precomputed offsets only after the previous phase has drained.
    phase = rows[0]["phase"]
    start_ns = monotonic_ns()
    cpu_start_ns = thread_time_ns()
    deadline_ns = start_ns + offsets[len(rows) - 1] + drain_ns
    outstanding = set()
    max_outstanding = 0
    next_arrival = 0
    limit = MAX_OUTSTANDING_BYTES // size
    failed_connection = None
    failure_status = "timeout"
    try:
        while monotonic_ns() < deadline_ns:
            end = min(len(rows), next_arrival + ARRIVAL_BATCH)
            while next_arrival < end:
                intended_ns = start_ns + offsets[next_arrival]
                now_ns = monotonic_ns()
                if now_ns < intended_ns or now_ns >= deadline_ns:
                    break
                row = rows[next_arrival]
                row["intended_ns"] = intended_ns
                row["release_ns"] = now_ns
                next_arrival += 1
                connection = connections[row["connection"]]
                connection_outstanding = len(connection.pending) + len(connection.in_flight)
                if connection_outstanding >= limit:
                    row["status"] = "overload"
                    continue
                enable_write = not connection.pending
                connection.pending.append(row)
                # Sending moves requests between queues, so only enqueue can raise the peak.
                max_outstanding = max(max_outstanding, connection_outstanding + 1)
                outstanding.add(connection)
                if enable_write:
                    selector.modify(connection.sock, selectors.EVENT_READ | selectors.EVENT_WRITE,
                                    connection)

            arrivals_left = next_arrival < len(rows)
            if not arrivals_left and not outstanding:
                break
            # Poll every registered socket while spinning toward the next arrival.
            timeout = 0
            if not arrivals_left or pacing == "selector":
                wake_ns = deadline_ns
                if arrivals_left:
                    wake_ns = min(deadline_ns, start_ns + offsets[next_arrival])
                # Cap the wait passed to the OS even for very low configured rates.
                wait_ns = max(0, min(NS_PER_SECOND, wake_ns - monotonic_ns()))
                timeout = wait_ns / NS_PER_SECOND
            for key, events in selector.select(timeout):
                if monotonic_ns() >= deadline_ns:
                    break
                connection = key.data
                try:
                    _poll_connection(selector, connection, events, size, deadline_ns)
                except (OSError, PeerError):
                    failed_connection = connection
                    raise
                if not connection.pending and not connection.in_flight:
                    outstanding.discard(connection)
    except (OSError, PeerError) as exc:
        failure_status = exc.status if isinstance(exc, PeerError) else "io_error"
        location = phase
        if failed_connection is not None:
            location += f" connection {failed_connection.index}"
        errors.append(f"{location}: {exc}")

    cpu_ns = thread_time_ns() - cpu_start_ns
    elapsed_ns = monotonic_ns() - start_ns
    if (failed_connection is None and failure_status == "timeout"
            and (outstanding or next_arrival < len(rows))):
        errors.append(f"{phase}: phase drain deadline reached")
    for connection in outstanding:
        status = failure_status
        if failed_connection is not None and connection is not failed_connection:
            status = "aborted"
        for row in connection.pending:
            row["status"] = status
        for row, _ in connection.in_flight:
            if row["status"] != "corrupt":
                row["status"] = status
    for i in range(next_arrival, len(rows)):
        rows[i]["intended_ns"] = start_ns + offsets[i]
    return dict(elapsed_ns=elapsed_ns, thread_cpu_ns=cpu_ns,
                max_outstanding_per_connection=max_outstanding)


def _check_before_teardown(selector):
    # Detect data or closure already queued after the last measured echo.
    for key, _ in selector.select(0):
        connection = key.data
        try:
            data = connection.sock.recv(1, socket.MSG_PEEK)
        except (BlockingIOError, InterruptedError):
            continue
        except OSError as exc:
            raise OSError(f"connection {connection.index} before Q: {exc}") from exc
        if data:
            raise PeerError("unexpected_data", f"connection {connection.index}: surplus data before Q")
        raise PeerError("eof", f"connection {connection.index}: EOF before Q")


def _send_control(sock, index, token, deadline_ns):
    try:
        sock.settimeout(_seconds_left(deadline_ns, "barrier"))
        sock.sendall(token)
    except OSError as exc:
        raise OSError(f"connection {index} sending {token!r}: {exc}") from exc


def _expect_control(sock, index, expected, deadline_ns):
    label = repr(expected) if expected else "EOF"
    try:
        sock.settimeout(_seconds_left(deadline_ns, "barrier"))
        data = sock.recv(1)
        _seconds_left(deadline_ns, "barrier")
    except OSError as exc:
        raise OSError(f"connection {index} waiting for {label}: {exc}") from exc
    if data != expected:
        actual = repr(data) if data else "EOF"
        raise PeerError("control_error", f"connection {index}: expected {label}, received {actual}")


def _finish(sockets, selector):
    deadline_ns = monotonic_ns() + TEARDOWN_TIMEOUT_SECONDS * NS_PER_SECOND
    _check_before_teardown(selector)
    for index, sock in enumerate(sockets):
        _send_control(sock, index, b"Q", deadline_ns)
    for index, sock in enumerate(sockets):
        _expect_control(sock, index, b"K", deadline_ns)
        _expect_control(sock, index, b"", deadline_ns)


def _execute(sockets, rows, *, size, rate, warmup, drain_seconds, setup_deadline_ns, pacing):
    errors = []
    phase_metrics = {}
    stage = "setup"
    try:
        _expect_control(sockets[0], 0, b"R", setup_deadline_ns)
        interval = NS_PER_SECOND / Fraction(str(rate))
        offsets = [i * interval.numerator // interval.denominator
                   for i in range(max(warmup, len(rows) - warmup))]
        drain_ns = max(1, int(drain_seconds * NS_PER_SECOND))
        with selectors.DefaultSelector() as selector:
            connections = [Connection(sock, index) for index, sock in enumerate(sockets)]
            for connection in connections:
                connection.sock.setblocking(False)
                selector.register(connection.sock, selectors.EVENT_READ, connection)
            warmup_rows = rows[:warmup]
            phase_metrics["warmup"] = _run_phase(
                selector, connections, warmup_rows, offsets, size, drain_ns, errors,
                pacing=pacing,
            )
            if errors or any(row["status"] != "ok" for row in warmup_rows):
                return errors, phase_metrics
            measure_rows = rows[warmup:]
            phase_metrics["measure"] = _run_phase(
                selector, connections, measure_rows, offsets, size, drain_ns, errors,
                pacing=pacing,
            )
            if not errors and all(row["status"] == "ok" for row in measure_rows):
                stage = "teardown"
                _finish(sockets, selector)
    except (OSError, ValueError, PeerError) as exc:
        errors.append(f"{stage}: {exc}")
    return errors, phase_metrics


def run_trial(sockets, *, active, size, rate, warmup, count, drain_seconds, pacing="spin"):
    """Return request rows, leaving connected sockets open for the caller to close.

    Pacing selects nonblocking polling or timed selector waits between arrivals.
    When trial errors occur, every row carries the same ``trial_errors`` tuple.
    A validated echo keeps its "ok" status even if the trial is incomplete.
    """
    sockets = tuple(sockets)
    _validate(len(sockets), active, size, rate, warmup, count, drain_seconds)
    if pacing not in PACING_MODES:
        raise ValueError("pacing must be 'spin' or 'selector'")
    rows = _new_rows(active, warmup, count)
    deadline_ns = monotonic_ns() + SETUP_TIMEOUT_SECONDS * NS_PER_SECOND
    try:
        for index, sock in enumerate(sockets):
            _send_control(sock, index, b"H", deadline_ns)
    except (OSError, ValueError) as exc:
        errors = [f"setup: {exc}"]
    else:
        errors, _ = _execute(sockets, rows, size=size, rate=rate, warmup=warmup,
                             drain_seconds=drain_seconds, setup_deadline_ns=deadline_ns,
                             pacing=pacing)
    if errors:
        trial_errors = tuple(errors)
        for row in rows:
            row["trial_errors"] = trial_errors
    return rows


def _seconds_left(deadline_ns, operation="connect"):
    remaining_ns = deadline_ns - monotonic_ns()
    if remaining_ns <= 0:
        raise TimeoutError(f"{operation} deadline reached")
    return remaining_ns / NS_PER_SECOND


def _resolve(host, port, deadline_ns):
    # getaddrinfo has no timeout parameter. Bound how long the CLI waits for it.
    result = queue.Queue(maxsize=1)

    def resolve():
        try:
            addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM,
                                           proto=socket.IPPROTO_TCP)
        except (OSError, ValueError) as exc:
            result.put(exc)
        else:
            result.put(addresses)

    threading.Thread(target=resolve, daemon=True).start()
    try:
        addresses = result.get(timeout=_seconds_left(deadline_ns))
    except queue.Empty as exc:
        raise TimeoutError("address lookup timed out") from exc
    if isinstance(addresses, Exception):
        raise addresses
    return addresses


def _connect(address, deadline_ns, stack):
    family, kind, protocol, _, endpoint = address
    with ExitStack() as attempt:
        sock = attempt.enter_context(socket.socket(family, kind, protocol))
        sock.settimeout(_seconds_left(deadline_ns))
        sock.connect(endpoint)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        stack.enter_context(attempt.pop_all())
    return sock


def _connect_all(host, port, registered, deadline_ns, stack):
    addresses = _resolve(host, port, deadline_ns)
    last_error = None
    for address in addresses:
        try:
            first = _connect(address, deadline_ns, stack)
        except OSError as exc:
            last_error = exc
        else:
            # Use the same endpoint throughout. Let the server register each
            # connection before the listener backlog can hold up another connect.
            sockets = [first]
            _send_control(first, 0, b"H", deadline_ns)
            for index in range(1, registered):
                sock = _connect(address, deadline_ns, stack)
                _send_control(sock, index, b"H", deadline_ns)
                sockets.append(sock)
            return sockets
        if monotonic_ns() >= deadline_ns:
            break
    raise OSError(last_error or "host has no TCP addresses")


def _p99(values):
    ordered = sorted(values)
    return ordered[(99 * len(ordered) + 99) // 100 - 1] if ordered else None


def _phase_summary(rows, metrics):
    status_counts = Counter(row["status"] for row in rows)
    validated = status_counts["ok"]
    elapsed_ns = metrics.get("elapsed_ns")
    return {
        "requested": len(rows),
        "sent": sum(row["send_ns"] is not None for row in rows),
        "validated": validated,
        "status_counts": dict(status_counts),
        "elapsed_ns": elapsed_ns,
        "completed_per_second": validated * NS_PER_SECOND / elapsed_ns if elapsed_ns else None,
        "latency_p99_ns": _p99(row["latency_ns"] for row in rows if row["status"] == "ok"),
        "send_lag_p99_ns": _p99(row["send_lag_ns"] for row in rows if row["send_ns"] is not None),
        "thread_cpu_ns": metrics.get("thread_cpu_ns"),
        "max_outstanding_per_connection": metrics.get("max_outstanding_per_connection"),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--registered", type=int, required=True)
    parser.add_argument("--active", type=int, required=True)
    parser.add_argument("--size", type=int, choices=(64, 4096), required=True)
    parser.add_argument("--rate", type=float, required=True, help="intended requests per second")
    parser.add_argument("--warmup", type=int, required=True, help="warm-up request count")
    parser.add_argument("--count", type=int, required=True, help="measured request count")
    parser.add_argument("--drain-seconds", type=float, required=True,
                        help="time allowed after the last intended arrival in each phase")
    parser.add_argument("--pacing", choices=PACING_MODES, default="spin",
                        help="spin with nonblocking socket polls (default) or use timed selector waits")
    parser.add_argument("--output", type=Path, required=True, help="new run directory")
    args = parser.parse_args(argv)
    try:
        _validate(args.registered, args.active, args.size, args.rate, args.warmup,
                  args.count, args.drain_seconds)
        if not args.host.strip():
            raise ValueError("host must be nonempty")
        if not 1 <= args.port <= 65535:
            raise ValueError("port must be between 1 and 65535")
        args.output.mkdir()
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    rows = _new_rows(args.active, args.warmup, args.count)
    phase_metrics = {}
    with ExitStack() as stack:
        deadline_ns = monotonic_ns() + SETUP_TIMEOUT_SECONDS * NS_PER_SECOND
        try:
            sockets = _connect_all(args.host, args.port, args.registered, deadline_ns, stack)
        except (OSError, ValueError) as exc:
            errors = [f"setup: {exc}"]
        else:
            errors, phase_metrics = _execute(
                sockets, rows, size=args.size, rate=args.rate, warmup=args.warmup,
                drain_seconds=args.drain_seconds, setup_deadline_ns=deadline_ns,
                pacing=args.pacing,
            )

    config = vars(args).copy()
    del config["output"]
    config.update(setup_timeout_seconds=SETUP_TIMEOUT_SECONDS,
                  teardown_timeout_seconds=TEARDOWN_TIMEOUT_SECONDS,
                  max_outstanding_bytes_per_connection=MAX_OUTSTANDING_BYTES,
                  max_send_attempts_per_request=args.size + SEND_RETRY_ALLOWANCE)
    phases = {
        "warmup": _phase_summary(rows[:args.warmup], phase_metrics.get("warmup", {})),
        "measure": _phase_summary(rows[args.warmup:], phase_metrics.get("measure", {})),
    }
    complete = not errors and all(row["status"] == "ok" for row in rows)
    summary = dict(complete=complete, config=config, phases=phases, errors=errors)
    with (args.output / "requests.csv").open("x", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=REQUEST_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    with (args.output / "summary.json").open("x", encoding="utf-8") as output:
        json.dump(summary, output, indent=2)
        output.write("\n")
    return 0 if complete else 1


if __name__ == "__main__":
    raise SystemExit(main())

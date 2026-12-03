"""Independent bulk echo reference for client calibration on Linux."""

import argparse
import ipaddress
import json
import math
import os
from pathlib import Path
import selectors
import signal
import socket
import sys
import time


CHUNK_BYTES = 64 * 1024
CLEANUP_SECONDS = 0.25


def _remaining(deadline, operation):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"{operation}: deadline expired")
    return remaining


def _read_control_byte(peer, deadline, operation):
    peer.settimeout(_remaining(deadline, operation))
    try:
        return peer.recv(1)
    except TimeoutError as exc:
        raise TimeoutError(f"{operation}: deadline expired") from exc
    except OSError as exc:
        raise OSError(f"{operation}: {exc}") from exc


def _expect(peer, expected, deadline, operation):
    actual = _read_control_byte(peer, deadline, operation)
    if not actual:
        raise EOFError(f"{operation}: EOF waiting for {expected!r}")
    if actual != expected:
        raise ValueError(f"{operation}: expected {expected!r}, received {actual!r}")


def _validate(config):
    registered, active = config["registered"], config["active"]
    if not 1 <= registered <= 256 or not 1 <= active <= min(registered, 64):
        raise ValueError("require 1..256 registered and 1..64 active, with active <= registered")
    if config["size"] not in (64, 4096):
        raise ValueError("size must be 64 or 4096")
    if config["warmup"] < 0 or config["count"] < 0:
        raise ValueError("warmup and count must be nonnegative")
    if not math.isfinite(config["timeout"]) or config["timeout"] <= 0:
        raise ValueError("timeout must be finite and positive")

    cpus = config["worker_cpus"]
    if cpus:
        if not hasattr(os, "sched_getaffinity") or not hasattr(os, "sched_setaffinity"):
            raise ValueError("worker CPU affinity requires Linux sched affinity")
        if len(set(cpus)) != len(cpus) or not set(cpus) <= os.sched_getaffinity(0):
            raise ValueError("worker CPUs must be distinct members of the current affinity mask")


def _frame_share(total, active, index):
    whole, extra = divmod(total, active)
    return whole + int(index < extra)


def _close_inherited_fds(peer_fd, control_fd):
    # Close sibling sockets and control channels, including any client endpoints
    # inherited from a caller of serve_accepted. They must not mask peer EOF.
    keep = {peer_fd, control_fd}
    for path in ("/proc/self/fd", "/dev/fd"):
        try:
            descriptors = os.listdir(path)
        except OSError:
            continue
        for name in descriptors:
            if name.isdecimal():
                fd = int(name)
                if fd not in keep:
                    os.closerange(fd, fd + 1)
        return

    low = 0
    for fd in sorted(keep):
        os.closerange(low, fd)
        low = fd + 1
    os.closerange(low, os.sysconf("SC_OPEN_MAX"))


def _echo_worker(peer, control, expected, cpu):
    # The parent enforces the shared deadline and shuts down sockets on failure.
    # Blocking I/O here avoids readiness polling on every data chunk.
    echoed = 0
    start = end = cpu_ns = actual_affinity = error = None
    try:
        _close_inherited_fds(peer.fileno(), control.fileno())
        if cpu is not None:
            os.sched_setaffinity(0, {cpu})
            actual_affinity = sorted(os.sched_getaffinity(0))
            if actual_affinity != [cpu]:
                raise RuntimeError(f"requested CPU {cpu}, got affinity {actual_affinity}")
        control.sendall(b"R")
        if control.recv(1) != b"G":
            raise RuntimeError("worker start cancelled")
        # R is already sent, so the parent is done setting socket 0's mode.
        peer.setblocking(True)
        cpu_start = time.process_time_ns()
        start = time.monotonic_ns()
        while echoed < expected:
            # The byte budget locates Q after the opaque payload.
            chunk = peer.recv(min(CHUNK_BYTES, expected - echoed))
            if not chunk:
                raise EOFError(f"EOF after {echoed} of {expected} payload bytes")
            pending = memoryview(chunk)
            while pending:
                sent = peer.send(pending)
                if not sent:
                    raise OSError("send returned zero while echoing payload")
                echoed += sent
                pending = pending[sent:]
    except (Exception, KeyboardInterrupt) as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        if start is not None:
            cpu_ns = time.process_time_ns() - cpu_start
            end = time.monotonic_ns()
        report = {
            "echoed_bytes": echoed,
            "cpu_ns": cpu_ns,
            "wall_start_ns": start,
            "wall_end_ns": end,
            "elapsed_ns": end - start if end is not None else None,
            "actual_affinity": actual_affinity,
            "error": error,
        }
        control.sendall(json.dumps(report).encode("ascii"))
    os._exit(1 if error else 0)


class _Worker:
    def __init__(self, peer, index, config):
        cpus = config["worker_cpus"]
        cpu = cpus[index % len(cpus)] if cpus else None
        warmup = _frame_share(config["warmup"], config["active"], index)
        measured = _frame_share(config["count"], config["active"], index)
        expected = (warmup + measured) * config["size"]
        self.record = {
            "connection": index,
            "assigned_cpu": cpu,
            "warmup_frames": warmup,
            "measured_frames": measured,
            "expected_bytes": expected,
            "echoed_bytes": None,
            "cpu_ns": None,
            "wall_start_ns": None,
            "wall_end_ns": None,
            "elapsed_ns": None,
            "actual_affinity": None,
            "error": None,
        }
        self.prefix = f"worker {index}"
        self.report = bytearray()
        self.report_read = False
        self.reaped = False
        self.control, child_control = socket.socketpair()
        try:
            self.pid = os.fork()
        except BaseException:
            self.control.close()
            child_control.close()
            raise
        if self.pid == 0:
            try:
                _echo_worker(peer, child_control, expected, cpu)
            finally:
                os._exit(1)
        child_control.close()
        self.record["pid"] = self.pid

    def wait_ready(self, deadline):
        self.control.settimeout(_remaining(deadline, f"{self.prefix} readiness"))
        try:
            marker = self.control.recv(1)
        except TimeoutError as exc:
            raise TimeoutError(f"{self.prefix} readiness: deadline expired") from exc
        if marker != b"R":
            self.report.extend(marker)
            raise RuntimeError(f"{self.prefix} exited before readiness")

    def read_report(self, errors):
        chunk = self.control.recv(4096)
        if chunk:
            self.report.extend(chunk)
            return

        self.report_read = True
        try:
            # During failed setup, this worker's ready byte may still be queued.
            payload = self.report[1:] if self.report.startswith(b"R") else self.report
            report = json.loads(payload) if payload else None
        except ValueError:
            report = None
        if not isinstance(report, dict):
            self.record["error"] = "missing or invalid worker report"
        else:
            self.record.update(report)
            if not report["error"] and report["echoed_bytes"] != self.record["expected_bytes"]:
                self.record["error"] = "worker report did not match its byte budget"
        if self.record["error"]:
            errors.append(f"{self.prefix}: {self.record['error']}")

    def reap(self, options, errors):
        if self.reaped:
            return True
        try:
            pid, status = os.waitpid(self.pid, options)
        except ChildProcessError as exc:
            self.reaped = True
            errors.append(f"{self.prefix}: cannot reap PID {self.pid}: {exc}")
            return True
        if not pid:
            return False
        self.reaped = True
        exit_code = os.waitstatus_to_exitcode(status)
        self.record["exit_code"] = exit_code
        if exit_code != 0:
            errors.append(f"{self.prefix}: PID {self.pid} exited with status {exit_code}")
        return True


def _collect_reports(workers, deadline, errors, *, abort_on_error):
    with selectors.DefaultSelector() as selector:
        for worker in workers:
            if not worker.report_read:
                worker.control.setblocking(False)
                selector.register(worker.control, selectors.EVENT_READ, worker)
        while selector.get_map():
            wait = _remaining(deadline, "waiting for worker reports")
            for key, _ in selector.select(min(wait, 1.0)):
                worker = key.data
                worker.read_report(errors)
                if worker.report_read:
                    selector.unregister(worker.control)
                if errors and abort_on_error:
                    return


def _check_queued_surplus(sockets):
    for index, peer in enumerate(sockets):
        peer.setblocking(False)
        try:
            extra = peer.recv(1, socket.MSG_PEEK)
        except BlockingIOError:
            continue
        except OSError as exc:
            raise OSError(f"connection {index} checking for surplus input: {exc}") from exc
        if extra:
            raise ValueError(f"connection {index} sent surplus input after Q: {extra!r}")


def _finish(sockets, deadline, require_peer_eof):
    for index, peer in enumerate(sockets):
        _expect(peer, b"Q", deadline, f"connection {index} teardown")
    _check_queued_surplus(sockets)
    for index, peer in enumerate(sockets):
        operation = f"connection {index} acknowledgment"
        peer.settimeout(_remaining(deadline, operation))
        try:
            peer.sendall(b"K")
            peer.shutdown(socket.SHUT_WR)
        except OSError as exc:
            raise OSError(f"{operation}: {exc}") from exc
    if require_peer_eof:
        # The standalone client closes all fds after it receives all K/EOF.
        for index, peer in enumerate(sockets):
            extra = _read_control_byte(peer, deadline, f"connection {index} waiting for client EOF")
            if extra:
                raise ValueError(f"connection {index} sent surplus input after Q: {extra!r}")
    else:
        # In-process callers may still own open client descriptors after K/EOF.
        _check_queued_surplus(sockets)


def _abort(workers, sockets, errors):
    # Wake blocking echo operations and workers still waiting for the start
    # command. Give them a short common window to report their partial work.
    for peer in sockets:
        try:
            peer.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    for worker in workers:
        try:
            worker.control.shutdown(socket.SHUT_WR)
        except OSError:
            pass
    try:
        _collect_reports(workers, time.monotonic() + CLEANUP_SECONDS, errors,
                         abort_on_error=False)
    except (OSError, KeyboardInterrupt) as exc:
        errors.append(f"collecting failure evidence: {type(exc).__name__}: {exc}")

    for worker in workers:
        if not worker.reap(os.WNOHANG, errors):
            try:
                os.kill(worker.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    for worker in workers:
        worker.reap(0, errors)
        if not worker.report_read:
            worker.record["error"] = "worker did not report before cleanup"
            errors.append(f"{worker.prefix}: {worker.record['error']}")


def _serve(sockets, config):
    errors = []
    workers = []
    listener = None
    stage = "configuration"
    try:
        _validate(config)
        if "bind" in config:
            stage = "listen"
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((config["bind"], config["port"]))
            listener.listen(config["registered"])
            config["listening_port"] = listener.getsockname()[1]
            print(f"LISTENING {config['listening_port']}", file=sys.stderr, flush=True)

        setup_deadline = time.monotonic() + config["timeout"]
        for index in range(config["registered"]):
            stage = f"connection {index} setup"
            if listener is not None:
                listener.settimeout(_remaining(setup_deadline, stage))
                peer, _ = listener.accept()
                sockets.append(peer)
                peer.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            else:
                peer = sockets[index]
            _expect(peer, b"H", setup_deadline, stage)
        if listener is not None:
            listener.close()
            listener = None

        stage = "worker setup"
        # Keep interrupts pending until the parent has recorded every PID.
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
        try:
            for index in range(config["active"]):
                _remaining(setup_deadline, stage)
                workers.append(_Worker(sockets[index], index, config))
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        for worker in workers:
            worker.wait_ready(setup_deadline)

        stage = "ready barrier"
        sockets[0].settimeout(_remaining(setup_deadline, stage))
        sockets[0].sendall(b"R")
        deadline = time.monotonic() + config["timeout"]
        stage = "bulk echo"
        for worker in workers:
            worker.control.settimeout(_remaining(deadline, stage))
            worker.control.sendall(b"G")
        _collect_reports(workers, deadline, errors, abort_on_error=True)
        if not errors:
            for worker in workers:
                while not worker.reap(os.WNOHANG, errors):
                    time.sleep(min(0.001, _remaining(deadline, "reaping workers")))
        if not errors:
            stage = "teardown"
            _finish(sockets, deadline, config["require_peer_eof"])
    except (Exception, KeyboardInterrupt) as exc:
        errors.append(f"{stage}: {type(exc).__name__}: {exc}")
    finally:
        if errors and workers:
            _abort(workers, sockets, errors)
        for worker in workers:
            worker.control.close()
        for peer in sockets:
            peer.close()
        if listener is not None:
            listener.close()

    return {
        "complete": not errors,
        "errors": errors,
        "method": "client_calibration_bulk_echo",
        "client_eof_verified": bool(config["require_peer_eof"] and not errors),
        "cpu_clock": "process_time_ns",
        "wall_clock": "monotonic_ns",
        "config": config,
        "workers": [worker.record for worker in workers],
    }


def serve_accepted(sockets, *, active, size, warmup, count, timeout, worker_cpus, require_peer_eof=False):
    """Own the connected sockets in accept order, including setup and teardown."""
    sockets = list(sockets)
    return _serve(sockets, {
        "registered": len(sockets),
        "active": active,
        "size": size,
        "warmup": warmup,
        "count": count,
        "timeout": timeout,
        "require_peer_eof": require_peer_eof,
        "worker_cpus": list(worker_cpus) if worker_cpus is not None else [],
    })


def _positive_seconds(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("expected a finite, positive number of seconds")
    return seconds


def _cpu_list(value):
    try:
        return [int(cpu) for cpu in value.split(",")]
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected comma-separated CPU IDs") from exc


def _terminate_trial(signum, _frame):
    raise InterruptedError(f"received {signal.Signals(signum).name}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", type=ipaddress.IPv4Address, required=True)
    parser.add_argument("--port", type=int, required=True, help="TCP port (0 selects a free port)")
    parser.add_argument("--registered", type=int, required=True)
    parser.add_argument("--active", type=int, required=True)
    parser.add_argument("--size", type=int, choices=(64, 4096), required=True)
    parser.add_argument("--warmup", type=int, required=True, help="warm-up frame count")
    parser.add_argument("--count", type=int, required=True, help="measured frame count")
    parser.add_argument("--timeout", type=_positive_seconds, required=True,
                        help="seconds for setup and, separately, for echo and teardown")
    parser.add_argument("--worker-cpus", type=_cpu_list, default=[], metavar="CPU,CPU")
    parser.add_argument("--output", type=Path, required=True, metavar="NEWDIR")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be in 0..65535")
    config = vars(args).copy()
    config["require_peer_eof"] = True
    output = config.pop("output")
    config["bind"] = str(args.bind)
    try:
        output.mkdir()
        previous = signal.signal(signal.SIGTERM, _terminate_trial)
        try:
            receipt = _serve([], config)
        finally:
            signal.signal(signal.SIGTERM, previous)
        with (output / "summary.json").open("x", encoding="utf-8") as stream:
            json.dump(receipt, stream, indent=2)
            stream.write("\n")
    except OSError as exc:
        print(f"calibration peer: {exc}", file=sys.stderr)
        return 1
    for error in receipt["errors"]:
        print(error, file=sys.stderr)
    return 0 if receipt["complete"] else 1


if __name__ == "__main__":
    sys.exit(main())

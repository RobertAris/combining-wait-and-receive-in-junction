#!/usr/bin/env python3
"""Run the pinned TCP echo workload on a single grid split across pinned threads."""

import argparse
from collections import Counter
from contextlib import ExitStack
import ctypes
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import selectors
import struct
import sys
import threading
import time


NS = 1_000_000_000
EPOCH_LEAD_NS = 100_000_000
STARTUP_SECONDS = 10
COMPLETION_GRACE_NS = 2 * NS
RAW_ROW = struct.Struct("<QQQII")
ROW_FIELDS = ("release_ns", "send_ns", "complete_ns", "bytes_sent", "status")
ENGINE_SOURCE_SHA256 = "9064a06f7f6fa5d4adad1f85402328ac7b310107a9a72b6e580201726e72d232"


def clock_ns():
    # Use the same clock ID as the library, including on Darwin.
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC)


def _load_helpers(bench_dir):
    original_bytecode_setting = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(bench_dir))
    try:
        import echo_client
        import fast_client
    finally:
        sys.path.pop(0)
        sys.dont_write_bytecode = original_bytecode_setting
    for module in (echo_client, fast_client):
        want = (bench_dir / f"{module.__name__}.py").resolve()
        if Path(module.__file__).resolve() != want:
            raise ValueError(f"expected benchmark helper at {want}")
    return echo_client, fast_client


def bind_engine(path, fast):
    row_offsets = tuple(getattr(fast.Row, name).offset for name in ROW_FIELDS)
    if (ctypes.sizeof(fast.Row) != RAW_ROW.size or row_offsets != (0, 8, 16, 24, 28)
            or ctypes.sizeof(fast.PhaseStats) != 40):
        raise RuntimeError("unsupported native record layout")
    library = ctypes.CDLL(str(path))
    build_info = library.wr_shard_build_info
    build_info.argtypes = []
    build_info.restype = ctypes.c_char_p
    receipt = json.loads(build_info())
    if receipt.get("abi") != 1 or receipt.get("phase_engine.c") != ENGINE_SOURCE_SHA256:
        raise ValueError("unexpected sharded phase engine ABI or source pin")
    run = library.wr_run_shard
    run.argtypes = [
        ctypes.POINTER(ctypes.c_int),                 # compact ordered fds
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,  # active, size, rate
        ctypes.c_uint64, ctypes.c_uint32,              # first ID, total count
        ctypes.c_uint64, ctypes.c_uint64,              # drain, absolute epoch
        ctypes.c_uint32, ctypes.c_uint32,               # shard ID, shard count
        ctypes.POINTER(fast.Row), ctypes.POINTER(fast.PhaseStats),
    ]
    run.restype = ctypes.c_int
    return run, receipt


class ShardPhase:
    def __init__(self, fast, row_count):
        self.rows = (fast.Row * row_count)()
        self.stats = fast.PhaseStats(error_connection=-1)
        self.done = threading.Event()
        self.report = {"result": None, "error": None, "native_entry_ns": None,
                       "native_return_ns": None, "placement_before": None,
                       "placement_after": None}


class Phase:
    def __init__(self, fast, name, first_id, count, shards):
        self.name = name
        self.first_id = first_id
        self.count = count
        self.parts = [ShardPhase(fast, count // shards) for _ in range(shards)]
        self.start = threading.Event()
        self.epoch_ns = None
        self.deadline_ns = None
        self.all_workers_done_ns = None


def _observe_placement(getcpu):
    return {
        "affinity": sorted(os.sched_getaffinity(0)),
        "cpu": getcpu(),
    }


def _check_placement(cpu, observed):
    if observed["affinity"] != [cpu] or observed["cpu"] != cpu:
        raise RuntimeError(f"requested CPU {cpu}, observed {observed}")


def _governor(cpu):
    path = Path(f"/sys/devices/system/cpu/cpu{cpu}/cpufreq/scaling_governor")
    try:
        return {"path": str(path), "value": path.read_text(encoding="ascii").strip()}
    except OSError as exc:
        return {"path": str(path), "value": None, "errno": exc.errno}


def _error(exc):
    return f"{type(exc).__name__}: {exc}"


def _run_phases(args, run, sockets, phases, workers, drain_ns):
    getcpu = None
    if args.cpus is not None:
        if sys.platform != "linux":
            raise RuntimeError("CPU pinning requires Linux")
        getcpu = ctypes.CDLL(None, use_errno=True).sched_getcpu
        getcpu.argtypes = []
        getcpu.restype = ctypes.c_int

    ready = threading.Barrier(args.shards + 1, timeout=STARTUP_SECONDS)
    stop = threading.Event()

    def worker(shard_id, info, fds):
        cpu = info["requested_cpu"]
        info["native_thread_id"] = threading.get_native_id()
        try:
            if getcpu is not None:
                os.sched_setaffinity(0, {cpu})
                info["startup_placement"] = _observe_placement(getcpu)
                _check_placement(cpu, info["startup_placement"])
                info["governor"] = _governor(cpu)
        except Exception as exc:
            info["startup_error"] = _error(exc)
            ready.abort()
            return
        try:
            ready.wait()
        except threading.BrokenBarrierError:
            return

        for phase in phases:
            phase.start.wait()
            if stop.is_set():
                return
            part = phase.parts[shard_id]
            report = part.report
            try:
                if getcpu is not None:
                    report["placement_before"] = _observe_placement(getcpu)
                    _check_placement(cpu, report["placement_before"])
                report["native_entry_ns"] = clock_ns()
                report["result"] = run(
                    fds, args.active, args.size, args.rate, phase.first_id, phase.count,
                    drain_ns, phase.epoch_ns, shard_id, args.shards, part.rows,
                    ctypes.byref(part.stats),
                )
                report["native_return_ns"] = clock_ns()
                if getcpu is not None:
                    report["placement_after"] = _observe_placement(getcpu)
                    _check_placement(cpu, report["placement_after"])
            except Exception as exc:
                report["error"] = _error(exc)
            finally:
                part.done.set()
            if report["result"] != 0 or report["error"]:
                return

    threads = []
    try:
        for shard_id, info in enumerate(workers):
            owned = info["connection_indices"]
            fds = (ctypes.c_int * len(owned))(*(sockets[i].fileno() for i in owned))
            thread = threading.Thread(target=worker, args=(shard_id, info, fds),
                                      name=f"echo-shard-{shard_id}")
            thread.start()
            threads.append(thread)
        try:
            ready.wait()
        except threading.BrokenBarrierError as exc:
            raise RuntimeError("shard startup failed or exceeded its deadline") from exc

        for phase in phases:
            phase.epoch_ns = clock_ns() + EPOCH_LEAD_NS
            duration = (phase.count - 1) * NS // args.rate + drain_ns if phase.count else 0
            phase.deadline_ns = phase.epoch_ns + duration
            phase.start.set()
            for part in phase.parts:
                wait_ns = max(0, phase.deadline_ns + COMPLETION_GRACE_NS - clock_ns())
                if not part.done.wait(wait_ns / NS):
                    raise TimeoutError(f"{phase.name}: waiting for shard completion")
            phase.all_workers_done_ns = clock_ns()
            if any(part.report["result"] != 0 or part.report["error"] for part in phase.parts):
                return False
        return True
    finally:
        stop.set()
        ready.abort()
        for phase in phases:
            phase.start.set()
        # C uses only nonblocking I/O and the original absolute deadline. Join
        # before closing sockets or reading the storage it may still be writing.
        for thread in threads:
            thread.join()


def _execute(args, echo, run, phases, workers, drain_ns, connect_all, errors):
    stage = "setup"
    try:
        with ExitStack() as stack:
            deadline = echo.monotonic_ns() + echo.SETUP_TIMEOUT_SECONDS * NS
            sockets = connect_all(args.host, args.port, args.registered, deadline, stack)
            if len(sockets) != args.registered:
                raise ValueError(f"expected {args.registered} sockets, got {len(sockets)}")
            echo._expect_control(sockets[0], 0, b"R", deadline)
            selector = stack.enter_context(selectors.DefaultSelector())
            for index, sock in enumerate(sockets):
                sock.setblocking(False)
                selector.register(sock, selectors.EVENT_READ, echo.Connection(sock, index))

            stage = "workers"
            if not _run_phases(args, run, sockets, phases, workers, drain_ns):
                return False
            stage = "teardown"
            echo._finish(sockets, selector)
    except Exception as exc:
        errors.append(f"{stage}: {_error(exc)}")
        return False
    return True


def _row_blocks(rows):
    if sys.byteorder == "little":
        yield memoryview(rows).cast("B")
        return
    for offset in range(0, len(rows), 4096):
        yield b"".join(RAW_ROW.pack(*(getattr(row, name) for name in ROW_FIELDS))
                       for row in rows[offset:offset + 4096])


def _save_rows(path, rows, sha256):
    expected_size = len(rows) * RAW_ROW.size
    digest = hashlib.sha256()
    with path.open("xb") as stream:
        for block in _row_blocks(rows):
            digest.update(block)
            if stream.write(block) != len(block):
                raise OSError(f"{path}: short row write")
    checksum = digest.hexdigest()
    if path.stat().st_size != expected_size or sha256(path) != checksum:
        raise OSError(f"{path}: row file failed size or SHA-256 verification")
    return {"file": path.name, "bytes": expected_size, "row_count": len(rows), "sha256": checksum}


def _phase_metadata(args, fast, phase, workers, errors):
    epoch = phase.epoch_ns
    pieces = []
    for shard_id, part in enumerate(phase.parts):
        prefix = f"{phase.name} shard {shard_id}"
        report = part.report
        report.update(_save_rows(args.output / f"{phase.name}-shard-{shard_id}.bin",
                                 part.rows, fast._library_sha256))
        stats = part.stats
        report["engine_stats"] = {name: getattr(stats, name) for name, _ in stats._fields_}
        owned = workers[shard_id]["connection_indices"]
        error_connection = stats.error_connection
        report["global_error_connection"] = (
            owned[error_connection] if 0 <= error_connection < len(owned) else None
        )
        report["shard_id"] = shard_id
        report["first_phase_index"] = shard_id
        report["phase_index_stride"] = args.shards

        status_counts = Counter()
        malformed_ok = 0
        for local_index, row in enumerate(part.rows):
            status_counts[fast._status_name(row.status)] += 1
            if row.status == 1:
                index = shard_id + args.shards * local_index
                if (epoch is None or row.bytes_sent != args.size
                        or not epoch + index * NS // args.rate <= row.release_ns
                        <= row.send_ns <= row.complete_ns < phase.deadline_ns):
                    malformed_ok += 1
        report["status_counts"] = dict(status_counts)
        report["malformed_ok_rows"] = malformed_ok
        if report["error"]:
            errors.append(f"{prefix}: {report['error']}")
        if report["result"] == -1:
            errors.append(f"{prefix}: engine rejected arguments")
        elif report["result"] not in (None, 0):
            status = fast._status_name(stats.error_status)
            errors.append(f"{prefix}: {status}, connection {report['global_error_connection']}, "
                          f"errno {stats.system_errno}")
        elif report["result"] == 0 and (
            status_counts["ok"] != len(part.rows) or malformed_ok or stats.start_ns != epoch
        ):
            errors.append(f"{prefix}: invalid rows or phase clock after successful engine return")
        pieces.append(report)

    return {
        "name": phase.name,
        "first_global_id": phase.first_id,
        "count": phase.count,
        "epoch_ns": epoch,
        "last_intended_ns": (epoch + (phase.count - 1) * NS // args.rate
                             if epoch is not None and phase.count else None),
        "grid_end_exclusive_ns": epoch + phase.count * NS // args.rate if epoch is not None else None,
        "deadline_ns": phase.deadline_ns,
        "all_workers_done_ns": phase.all_workers_done_ns,
        "shards": pieces,
    }


def produce(args, *, fixture_connector=None):
    """Run one trial and retain every intended row, including failed phases."""
    echo, fast = _load_helpers(args.bench_dir)
    fast._validate(args)
    ipaddress.ip_address(args.host)
    if (not 1 <= args.shards <= 8 or args.active % args.shards
            or args.warmup % args.shards or args.count % args.shards):
        raise ValueError("1..8 shards must divide active, warmup and count")
    if args.cpus is None:
        if fixture_connector is None:
            raise ValueError("specify one distinct Linux CPU per shard")
    elif (len(args.cpus) != args.shards or len(set(args.cpus)) != args.shards
          or any(cpu < 0 for cpu in args.cpus)):
        raise ValueError("specify one distinct nonnegative CPU per shard")
    if args.size not in (64, 4096):
        raise ValueError("frame size must be 64 or 4096")

    args.output.mkdir()
    phases = (
        Phase(fast, "warmup", 0, args.warmup, args.shards),
        Phase(fast, "measure", args.warmup, args.count, args.shards),
    )
    workers = [
        {"shard_id": i, "connection_indices": list(range(i, args.active, args.shards)),
         "requested_cpu": args.cpus[i] if args.cpus is not None else None,
         "native_thread_id": None, "startup_error": None, "startup_placement": None,
         "governor": None}
        for i in range(args.shards)
    ]
    drain_ns = max(1, int(args.drain_seconds * NS))
    errors = []
    library_hash = receipt = None
    control_complete = False
    library_path = args.library.absolute()
    try:
        library_path = library_path.resolve()
        library_hash = fast._library_sha256(library_path)
        run, receipt = bind_engine(library_path, fast)
        if fast._library_sha256(library_path) != library_hash:
            raise ValueError("phase engine library changed while loading")
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
        errors.append(f"library: {_error(exc)}")
    else:
        control_complete = _execute(
            args, echo, run, phases, workers, drain_ns,
            fixture_connector if fixture_connector is not None else echo._connect_all, errors,
        )

    for info in workers:
        if info["startup_error"]:
            errors.append(f"shard {info['shard_id']} startup: {info['startup_error']}")
    # Raw file writes, checksums and row summaries all happen after native work.
    phase_reports = [_phase_metadata(args, fast, phase, workers, errors) for phase in phases]
    metadata = {
        "schema_version": 1,
        "generator": "sharded-spin-poll",
        "complete": control_complete and not errors,
        "control_complete": control_complete,
        "errors": errors,
        "config": {
            **vars(args), "bench_dir": str(args.bench_dir.resolve()),
            "output": str(args.output.resolve()), "library": str(library_path),
            "drain_ns": drain_ns, "epoch_lead_ns": EPOCH_LEAD_NS,
            "setup_timeout_seconds": echo.SETUP_TIMEOUT_SECONDS,
            "worker_startup_seconds": STARTUP_SECONDS,
            "teardown_timeout_seconds": echo.TEARDOWN_TIMEOUT_SECONDS,
            "max_outstanding_bytes_per_connection": echo.MAX_OUTSTANDING_BYTES,
            "max_send_attempts_per_request": args.size + echo.SEND_RETRY_ALLOWANCE,
        },
        "environment": {"platform": sys.platform, "uname": list(os.uname()),
                        "python": sys.version, "socketpair_fixture": fixture_connector is not None},
        "hashes": {
            "library_sha256": library_hash,
            "producer_sha256": fast._library_sha256(Path(__file__)),
            "fast_client_sha256": fast._library_sha256(Path(fast.__file__)),
            "echo_client_sha256": fast._library_sha256(Path(echo.__file__)),
            "library_build": receipt,
        },
        "raw_rows": {
            "format": RAW_ROW.format, "row_bytes": RAW_ROW.size, "fields": ROW_FIELDS,
            "status_codes": fast.ROW_STATUSES, "clock": "CLOCK_MONOTONIC",
            "phase_index": "first_phase_index + phase_index_stride * local_row_index",
            "global_id": "first_global_id + phase_index",
            "connection": "phase_index % active",
            "intended_ns": "epoch_ns + floor(phase_index * 1000000000 / rate)",
            "zero_record": "Unscheduled row. A phase without an epoch never started.",
        },
        "workers": workers,
        "phases": phase_reports,
    }
    with (args.output / "metadata.json").open("x", encoding="utf-8") as stream:
        json.dump(metadata, stream, indent=2)
        stream.write("\n")
    return metadata


def _cpus(text):
    try:
        return tuple(int(cpu) for cpu in text.split(","))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected comma-separated CPU IDs") from exc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--size", type=int, choices=(64, 4096), required=True)
    for name in ("registered", "active", "rate", "warmup", "count"):
        parser.add_argument(f"--{name}", type=int, required=True)
    parser.add_argument("--cpus", type=_cpus, required=True)
    parser.add_argument("--drain-seconds", type=float, default=10.0,
                        help="seconds after the final intended slot (default: 10)")
    for name in ("library", "output", "bench-dir"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    args.shards = len(args.cpus)
    try:
        report = produce(args)
    except (ImportError, OSError, ValueError) as exc:
        parser.exit(1, f"{_error(exc)}\n")
    for error in report["errors"]:
        print(error, file=sys.stderr)
    return 0 if report["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

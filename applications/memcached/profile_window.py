#!/usr/bin/env python3
"""Reduce a retained physical cache profile using causal, same-clock cuts.

For an allocation-bound trial, pass the pinned --allocation and --software
files and independent --client-host, --server-host and --server-boot values
from the physical deployment. TRIAL supplies arguments.json, service.json,
processes.json, client/, witness/, and cpu-samples.jsonl.
The verified 330544 launch layout uses /users/jahnke/<allocation target>.

For perf, retain both streams under TRIAL/perf with boot-id, time-namespace,
and NAME.{samples.txt,header.txt,events.txt,loss.txt}. Allocation-bound perf
also requires NAME.{stat,elf.sha256} from the producer's live target and
the hostname and recording command from perf report --header-only, including
the original output path in the verified service instance's perf directory.
Historical replay without pins uses the archived boot and endpoint and CPU
sampler membership. It requires an ordinary group for CPU-only replay and
a diagnostic group for perf, with weaker process and ELF provenance.
Legacy perf accepts clock-only headers and checks any recorded hostname and
command against the server witness, sampler PID and fixed-period event.
"""

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
import getopt
import hashlib
from pathlib import Path, PurePosixPath
import re
import struct
import sys
from uuid import UUID

import numpy as np

import cpu_accounting as cpu
from allocation import (CONNECTIONS, PREPARE_RESERVE_SECONDS, START_RESERVE_SECONDS, TOTAL_SECONDS,
                        WARMUP_SECONDS, load_allocation)
from metrics import RESULT

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "benchmark"))
import profile_witness as witness
from summarize_profile import PERF_CLOCK, SAMPLE, split_location


NS = 1_000_000_000
PERIOD = 200003
HEADER = struct.Struct("<8sQ")
RESULT_CHUNK = 65536 * RESULT.itemsize
# Linux PROC_TIME_INIT_INO. The physical group and sampler run on the host.
HOST_TIME_NAMESPACE = "time:[4026531834]"
WITNESS_FIELDS = ("seq", "client_before_ns", "server_ns", "client_after_ns")
CAPTURES = {"runtime": "foreground", "iokernel": "iokernel"}
# The launch contract in allocation 330544's inputs/arm_identity.py, relative
# to the independently pinned allocation target.
ARMS = {
    "libevent": ("stock", "cache/junction_run", "native"),
    "native": ("native", "cache/junction_run", "native"),
    "stock-runtime": ("stock", "baseline/build/junction/junction_run", "baseline"),
    "trace": ("diagnostic", "cache/junction_run", "native"),
    "original": ("native", "cache/junction_run-original", "native"),
    "lazy": ("native", "cache/junction_run-lazy", "native"),
}


def records(evidence, name):
    for seq, line in enumerate(evidence.lines(name), 1):
        label = f"{name}:{seq}"
        cpu.require(line.endswith("\n"), f"{label}: incomplete record")
        yield witness.json_object(line, label)


def hostname(value):
    name = witness.nonempty_string(value, "clock or sampler hostname").removesuffix(".").lower()
    cpu.require(len(name) <= 253 and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                                        for label in name.split(".")), "invalid physical hostname")
    return name


def read_witnesses(evidence, group, expected_clocks, arguments):
    names = ["collection/metadata.json", "collection/meta.json"]
    present = [name for name in names if evidence.path(name).exists()]
    cpu.require(len(present) == 1, "expected one witness metadata.json or meta.json")
    metadata = evidence.object(present[0])
    status = evidence.object("collection/status.json")
    witness.require_success(status, "collector status")
    cpu.require(status.get("errors") == [] and metadata.get("mode") == status.get("mode") == "ssh"
                and metadata.get("clock") == witness.CLOCK, "expected a clean physical clock collection")
    trial_id = witness.trial_identity(group, metadata, status, arguments)
    exits = witness.require_object(status.get("exits"), "clock service exits")
    clocks = {}
    for role, (boot, host) in expected_clocks.items():
        identity = witness.require_object(metadata.get(role), f"{role} clock identity")
        cpu.require(witness.integer(exits.get(role), f"{role} clock exit") == 0,
                    f"{role} clock service did not exit cleanly")
        cpu.require(identity.get("clock") == witness.CLOCK and identity.get("boot_id") == boot
                    and identity.get("time_namespace") == HOST_TIME_NAMESPACE,
                    f"{role} clock, boot or time namespace mismatch")
        observed_host = hostname(identity.get("hostname"))
        cpu.require(host is None or observed_host == hostname(host), f"{role} clock hostname mismatch")
        witness.integer(identity.get("pid"), f"{role} clock service PID", 1)
        clocks[role] = identity

    rows = []
    for seq, row in enumerate(records(evidence, "collection/witness.jsonl"), 1):
        for field in WITNESS_FIELDS:
            witness.integer(row.get(field), f"witness {seq} {field}", 1)
        cpu.require(row["seq"] == seq, "missing or out-of-sequence witness")
        witness.check_order(row, rows[-1] if rows else None)
        rows.append({field: row[field] for field in WITNESS_FIELDS})
    cpu.require(len(rows) == witness.integer(status.get("count"), "witness count", 2),
                "witness count disagrees with collector status")
    return rows, clocks, trial_id


def server_measurement_cut(rows, start, end):
    """The inner witnesses put both server cut points strictly in measurement."""
    after_start = next((row for row in rows if row["client_before_ns"] > start), None)
    before_end = next((row for row in reversed(rows) if row["client_after_ns"] < end), None)
    cpu.require(after_start and before_end and after_start["seq"] < before_end["seq"],
                "witnesses do not establish a strict interior measurement window")
    return after_start, before_end


def sampler_profile(threads):
    """Reconstruct expected membership from the first complete sampler identity."""
    for member in threads.values():
        witness.require_object(member, "sampler thread")
    profile = {"boot": cpu.SERVER_BOOT, "host": cpu.SERVER_HOST}
    for role, process in (("foreground", "foreground"), ("ias_poll", "iokernel")):
        leaders = [member for member in threads.values() if member["role"] == role]
        cpu.require(len(leaders) == 1, f"expected one {role} sampler leader")
        leader = leaders[0]
        pid = witness.integer(leader["pid"], f"{role} PID", 1)
        profile[process] = {
            "pid": pid,
            "start_ticks": leader["process_start_ticks"],
            "exe": cpu.absolute_path(leader["exe"], f"{role} executable"),
            "file": {"device": leader["exe_devno"], "inode": leader["exe_inode"]},
        }
    foreground, iokernel = profile["foreground"], profile["iokernel"]
    cpu.require(foreground["pid"] != iokernel["pid"], "foreground and iokernel PIDs coincide")
    iokernel["threads"] = {tid: member["start_ticks"] for tid, member in threads.items()
                           if member["pid"] == iokernel["pid"]}
    cpu.require(str(iokernel["pid"]) in iokernel["threads"] and len(iokernel["threads"]) >= 2,
                "iokernel sampler requires the poller and control helpers")
    return profile


def read_samples(evidence, lo, hi, profile=None):
    first = last = previous = stop = None
    count = selected = 0
    for row in records(evidence, "case/cpu-samples.jsonl"):
        cpu.require(stop is None, "sampler record follows stop")
        if row.get("kind") == "stop":
            cpu.require(previous is not None and type(row.get("seq")) is int and row["seq"] == count
                        and cpu.uint(row.get("at_ns")) and row["at_ns"] >= previous["after_ns"],
                        "invalid sampler stop record")
            stop = row
            continue
        threads = witness.require_object(row.get("threads"), "sampler threads")
        witness.require_object(row.get("run_ns"), "sampler runtime counters")
        if profile is None:
            profile = sampler_profile(threads)
        cpu.require(row.get("time_namespace", HOST_TIME_NAMESPACE) == HOST_TIME_NAMESPACE
                    and row.get("clock", witness.CLOCK) == witness.CLOCK,
                    "sampler clock or time namespace mismatch")
        cpu.validate_sample(row, profile, count)
        if previous is not None:
            cpu.require(previous["after_ns"] < row["before_ns"], "nonmonotonic sampler brackets")
            cpu.require(threads == previous["threads"], "sampler process or thread identity changed")
            cpu.require(all(value >= previous["run_ns"][tid] for tid, value in row["run_ns"].items()),
                        "nonmonotonic schedstat counters")
        previous = row
        count += 1
        if lo < row["before_ns"] and row["after_ns"] < hi:
            if first is None:
                first = row
            last = row
            selected += 1
    cpu.require(stop is not None, "missing sampler stop record")
    cpu.require(selected >= 2, "fewer than two complete snapshots inside the server window")
    return first, last, {"validated_samples": count, "interior_samples": selected, "stop": stop}


def endpoint_cut(rows, server_times, sample):
    before, after = sample["before_ns"], sample["after_ns"]
    prev = bisect_left(server_times, before) - 1
    nxt = bisect_right(server_times, after)
    cpu.require(prev >= 0 and nxt < len(rows), "witnesses do not bracket a snapshot endpoint")
    preceding, following = rows[prev], rows[nxt]
    # The schedstat read comes after the preceding client_before and before
    # the following client_after. Keep timestamp ties in the uncertainty band.
    return {
        "sampler_seq": sample["seq"],
        "server_ns_bounds": [before, after],
        "client_ns_bounds": [preceding["client_before_ns"], following["client_after_ns"]],
        "preceding_witness": preceding,
        "following_witness": following,
    }


def digest_value(value, label):
    cpu.require(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None,
                f"{label}: invalid SHA-256")
    return value


def command_args(value, label):
    cpu.require(isinstance(value, list) and all(isinstance(arg, str) and arg for arg in value),
                f"{label}: invalid argv")
    return value


def check_bound_group(group, spec, args, root, client_host, diagnostic):
    cpu.require(group.get("allocation_sha256") == spec.sha256, "allocation digest mismatch")
    for key in ("target", "allocation_target"):
        cpu.require(group.get(key, spec.target) == spec.target, "client group allocation target mismatch")
    for key in ("host", "hostname"):
        if key in group:
            cpu.require(hostname(group[key]) == hostname(client_host), "client group hostname mismatch")
    spec.check_identity(group.get("boot"), group.get("service"), group.get("binary_sha256"), group.get("cpus"))
    cpu.require(group.get("diagnostic") is diagnostic, "client group diagnostic flag disagrees with trial")
    command = command_args(group.get("command"), "client group")
    cpu.require(len(command) >= 6 and PurePosixPath(command[0]).name == "group.py",
                "missing client group producer argv")
    group_plan, directory, binary, ip, port = command[1:6]
    rate = witness.integer(args.get("rate"), "trial rate", 1)
    seed = args.get("seed")
    cpu.require(type(seed) is int, "trial seed must be an integer")
    shards = witness.integer(args.get("shards"), "trial shard count", 1)
    cpu.require(shards == len(group["cpus"]), "argument shard count differs from client layout")
    plan = PurePosixPath(f"plans/r{rate}-s{seed}-n{shards}")
    cpu.require(group_plan == str(plan), "client group plan differs from trial rate, seed or shard count")
    cpu.require(binary == str(root / "client/cache/usr_client") and [ip, port] == list(map(str, spec.service))
                and PurePosixPath(directory).name == args["id"], "client group target, trial or endpoint argv mismatch")
    options = iter(command[6:])
    flags = {}
    for flag in options:
        cpu.require(flag not in flags and flag in ("--cpus", "--allocation", "--diagnostic"),
                    "unexpected or duplicate client group option")
        flags[flag] = True if flag == "--diagnostic" else next(options, None)
    cpu.require(flags.get("--diagnostic", False) is diagnostic and flags.get("--allocation")
                and flags.get("--cpus") == ",".join(map(str, group["cpus"])),
                "client group allocation, layout or diagnostic argv mismatch")
    for stats in ("before", "ready_stats", "after"):
        cpu.require(group[stats].get("threads") == "1", f"client {stats}: expected one service worker")
    cpu.require(int(group["ready_stats"]["curr_connections"]) - int(group["before"]["curr_connections"]) == CONNECTIONS,
                "allocation connection count mismatch")
    timings = (("started", PREPARE_RESERVE_SECONDS), ("launch_checked_at", START_RESERVE_SECONDS),
               ("start_released_at", START_RESERVE_SECONDS), ("ended", 0))
    for key, reserve in timings:
        spec.check_deadline(group.get(key), reserve)
    cpu.require(group["started"] <= group["launch_checked_at"] <= group["start_released_at"] <= group["ended"],
                "allocation launch timestamps out of order")
    return plan, PurePosixPath(directory), binary


def check_shard(shard, group, index, cpu_id, pids, bound_command):
    pid = witness.integer(shard.get("pid"), "client shard PID", 1)
    cpu.require(pid not in pids, "duplicate client shard PID")
    pids.add(pid)
    if bound_command is not None or "reported_pid" in shard:
        cpu.require(witness.integer(shard.get("reported_pid"), "reported client shard PID", 1) == pid,
                    "reported shard PID differs from launch PID")
    if bound_command is not None or "affinity" in shard:
        affinity = shard.get("affinity")
        cpu.require(affinity == [cpu_id] and type(affinity[0]) is int, "client shard affinity mismatch")
    if bound_command is not None or "exact_elf" in shard:
        cpu.require(shard.get("exact_elf") is True, "client shard lacks exact ELF proof")
    if bound_command is not None or "start_ticks" in shard:
        witness.integer(shard.get("start_ticks"), "client shard start ticks", 1)
    if bound_command is not None or "observed_binary_sha256" in shard:
        observed = digest_value(shard.get("observed_binary_sha256"), "observed client shard ELF")
        cpu.require(observed == group.get("binary_sha256"), "observed client shard ELF digest mismatch")
    ip, port = map(str, group["service"])
    prefix = ["taskset", "-c", str(cpu_id)]
    if bound_command is not None:
        plan, directory, binary = bound_command
        expected = [*prefix, binary, ip, port, str(plan / f"shard-{index}.bin"),
                    str(directory / f"result-{index}.bin"), str(directory / f"ready-{index}"),
                    str(directory / "START")]
        cpu.require(shard.get("argv") == expected and shard.get("observed_exe") == binary,
                    "client shard argv or observed executable mismatch")
    elif "argv" in shard or "observed_exe" in shard:
        argv = command_args(shard.get("argv"), "legacy client shard")
        cpu.require(len(argv) >= 6 and argv[:3] == prefix and argv[4:6] == [ip, port]
                    and shard.get("observed_exe", argv[3]) == argv[3],
                    "legacy client shard argv or observed executable mismatch")


def check_service(receipt, args, spec, root, pins, server_boot):
    arm = args.get("arm")
    cpu.require(isinstance(arm, str) and arm in ARMS, "unknown cache arm")
    mode, runtime, tree = ARMS[arm]
    server = root / "server"
    cache = server / "cache"
    runtime = str(server / runtime)
    guest = str(cache / ("memcached-trace" if arm == "trace" else "memcached"))
    libevent = str(cache / "libevent-2.1.so.7")
    iokernel = str(server / "baseline/lib/caladan/iokerneld")
    config = str(cache / "foreground-fast10.config")
    ip, port = spec.service
    env = ["MEMCACHED_JUNCTION_WAIT_RECV=" + ("0" if mode == "stock" else "1")]
    if arm == "trace":
        env.append("MEMCACHED_JUNCTION_WAIT_RECV_TRACE=65536")
    argv = [runtime, config, f"--interpreter_path={server}/{tree}/install/bin/ld.so",
            f"--glibc_path={server}/{tree}/install/lib/", f"--ld_path={cache}", "--env", *env,
            "--uid=20013", "--gid=5201", "--port=42", "--", guest, "-l", ip, "-p", str(port),
            "-U", "0", "-t", "1", "-m", "64", "-c", "2048", "-B", "ascii", "-W", "-X", "-A"]
    cpu.require(receipt.get("usr_mode") == mode and receipt.get("argv") == argv
                and receipt.get("stack") == "junction" and receipt.get("mapping_scope") == "junction_guest",
                "service mode, argv or mapping scope differs from selected arm")
    cpu.require(witness.integer(receipt.get("threads"), "service worker count", 1) == 1
                and witness.integer(receipt.get("port"), "service port", 1) == port,
                "service endpoint or worker count mismatch")
    config_lines = [line.split() for line in receipt["config_text"].splitlines() if line.strip()]
    cpu.require(receipt.get("foreground_config") == config
                and [line for line in config_lines if line[0] == "host_addr"] == [["host_addr", ip]]
                and [line for line in config_lines if line[0] == "runtime_kthreads"] == [["runtime_kthreads", "1"]],
                "runtime configuration endpoint or worker count mismatch")
    phase = receipt["phase"]
    cpu.require(receipt.get("boot") == phase.get("boot") == server_boot, "service or phase boot mismatch")
    cpu.require(witness.nonempty_string(args.get("id"), "trial argument ID") == receipt.get("instance")
                and witness.nonempty_string(args.get("token"), "trial launch token") == receipt.get("launch_token"),
                "service instance or token differs from trial arguments")
    objects = [(receipt["exe"], runtime, runtime, "runtime_sha256"),
               (receipt["mapped"]["memcached"], guest, guest, "server_elf_sha256"),
               (receipt["mapped"]["libevent"], libevent + ".0.1", libevent, "libevent_sha256"),
               (phase["iokernel"], iokernel, iokernel, None)]
    for item, path, key, digest_key in objects:
        expected = digest_value(pins.get(key), f"software pin for {key}")
        cpu.require(item.get("path") == path and item.get("sha256") == expected
                    and (digest_key is None or receipt.get(digest_key) == expected),
                    f"loaded object disagrees with independent software pin: {path}")


def bound_profile(receipt, processes, server_host, server_boot):
    cpu.require(processes.get("boot") == server_boot, "live processes boot mismatch")
    host = processes.get("host")
    cpu.require(hostname(host) == hostname(server_host), "live processes hostname mismatch")
    profile = {"boot": server_boot, "host": host}
    for role, pid, launch in (
        ("foreground", receipt.get("pid"), receipt["exe"]),
        ("iokernel", receipt["phase"]["iokernel"].get("pid"), receipt["phase"]["iokernel"]),
    ):
        process = witness.require_object(processes.get(role), f"live {role} process")
        pid = witness.integer(pid, f"receipt {role} PID", 1)
        path = cpu.absolute_path(launch["path"], f"receipt {role} executable")
        file = cpu.file_identity(launch, path)
        cpu.require(witness.integer(process.get("pid"), f"live {role} PID", 1) == pid
                    and process.get("exe") == path and file is not None,
                    f"live {role} PID or executable differs from receipt")
        if role == "foreground" or "file" in process:
            live_file = witness.require_object(process.get("file"), f"live {role} executable identity")
            cpu.require(cpu.file_identity({**live_file, "path": path}, path) == file,
                        f"live {role} executable inode differs from receipt")
        start = witness.integer(process.get("start_ticks"), f"live {role} start ticks", 1)
        launch_identity = receipt if role == "foreground" else launch
        if "start_ticks" in launch_identity:
            cpu.require(witness.integer(launch_identity["start_ticks"], f"receipt {role} start ticks", 1) == start,
                        f"live {role} process start differs from receipt")
        profile[role] = {"pid": pid, "start_ticks": start, "exe": path, "file": file,
                         "sha256": launch["sha256"]}
    iokernel = profile["iokernel"]
    threads = witness.require_object(processes["iokernel"].get("threads"), "live iokernel threads")
    for tid, start in threads.items():
        cpu.require(re.fullmatch(r"[1-9][0-9]*", tid) is not None, "invalid live iokernel TID")
        witness.integer(start, f"live iokernel TID {tid} start ticks", iokernel["start_ticks"])
    cpu.require(len(threads) >= 2 and threads.get(str(iokernel["pid"])) == iokernel["start_ticks"]
                and str(profile["foreground"]["pid"]) not in threads,
                "invalid live iokernel thread membership or leader")
    iokernel["threads"] = threads
    return profile


def result_counts(evidence, group, measurement, start_cut, end_cut, bound_command):
    shards = group.get("shards")
    cpu.require(isinstance(shards, list) and shards, "missing client result shards")
    cpus = group.get("cpus")
    cpu.require(isinstance(cpus, list) and len(cpus) == len(shards)
                and all(type(core) is int and core >= 0 for core in cpus)
                and len(set(cpus)) == len(cpus), "invalid client group CPU registration")
    paths = [f"case/client/result-{index}.bin" for index in range(len(shards))]
    actual_names = {path.name for path in evidence.path("case/client").glob("result-*.bin")}
    cpu.require(actual_names == {Path(name).name for name in paths}, "result shard inventory mismatch")
    begin, end = measurement
    start_lo, start_hi = start_cut["client_ns_bounds"]
    end_lo, end_hi = end_cut["client_ns_bounds"]
    cpu.require(begin < start_lo < start_hi < end_lo < end_hi < end,
                "client endpoint bounds overlap or leave the measurement window")
    counts = dict.fromkeys(("minimum", "maximum", "within_measurement", "before_measurement",
                            "at_or_after_measurement", "warmup_attempt_completed_in_measurement",
                            "measurement_attempt_completed_in_drain",
                            "unvalidated_records"), 0)
    pids = set()
    for index, (shard, name) in enumerate(zip(shards, paths, strict=True)):
        witness.require_object(shard, f"{name} shard registration")
        cpu.require(witness.integer(shard["shard"], "shard ordinal") == index
                    and witness.integer(shard["exit"], "shard exit") == 0,
                    f"{name}: shard registration, order or exit mismatch")
        cpu.require(witness.integer(shard.get("cpu"), f"{name} shard CPU") == cpus[index],
                    f"{name}: shard CPU mismatch with group registration")
        check_shard(shard, group, index, cpus[index], pids, bound_command)
        expected = digest_value(shard.get("result_sha256"), f"{name} result")
        digest = hashlib.sha256()
        size = 0
        with evidence.path(name).open("rb") as source:
            header = source.read(HEADER.size)
            cpu.require(len(header) == HEADER.size
                        and HEADER.unpack(header) == (b"MCRES1\0\0", group["start_ns"]),
                        f"{name}: result header or start_ns mismatch")
            digest.update(header)
            size += len(header)
            while block := source.read(RESULT_CHUNK):
                cpu.require(len(block) % RESULT.itemsize == 0, f"{name}: truncated result record")
                digest.update(block)
                size += len(block)
                rows = np.frombuffer(block, dtype=RESULT)
                attempt, written, complete, status = (rows[key] for key in RESULT.names)
                ok = status == 0
                # The asynchronous sender can observe full TX completion after RX.
                invalid = ((status > 2) | ((attempt != 0) & (attempt < group["start_ns"]))
                           | ((written != 0) & ((attempt == 0) | (written < attempt)))
                           | (ok & ((written == 0) | (complete < attempt))))
                cpu.require(not np.any(invalid), f"{name}: invalid status or noncausal result timestamps")
                # MCRES1 is positional in shard plan order, not completion order.
                # Count each row once, including different replies with equal stamps.
                measured = ok & (complete >= begin) & (complete < end)
                counts["minimum"] += int(np.count_nonzero(measured & (complete > start_hi)
                                                          & (complete < end_lo)))
                counts["maximum"] += int(np.count_nonzero(measured & (complete >= start_lo)
                                                          & (complete <= end_hi)))
                counts["within_measurement"] += int(np.count_nonzero(measured))
                counts["before_measurement"] += int(np.count_nonzero(ok & (complete < begin)))
                late = ok & (complete >= end)
                counts["at_or_after_measurement"] += int(np.count_nonzero(late))
                counts["warmup_attempt_completed_in_measurement"] += int(np.count_nonzero(
                    measured & (attempt < begin)))
                counts["measurement_attempt_completed_in_drain"] += int(np.count_nonzero(
                    late & (attempt >= begin) & (attempt < end)))
                counts["unvalidated_records"] += int(np.count_nonzero(~ok))
        cpu.require(size > HEADER.size, f"{name}: empty result shard")
        actual = digest.hexdigest()
        cpu.require(actual == expected, f"{name}: result SHA-256 mismatch")
        evidence.fingerprints[name] = {"bytes": size, "sha256": actual}
    cpu.require(0 < counts["minimum"] <= counts["maximum"] <= counts["within_measurement"],
                "no positive, ordered reply bounds inside the measurement window")
    return counts


def per_reply(numerator, replies):
    return [numerator / replies["maximum"], numerator / replies["minimum"]]


def perf_event_evidence(evidence, name):
    """Read the single event from the capture's retained perf evlist -v."""
    events = [line.strip() for line in evidence.lines(name) if line.strip()]
    cpu.require(len(events) == 1, f"{name}: expected one perf event")
    event = re.fullmatch(r"cycles:u:\s+(.+)", events[0])
    cpu.require(event is not None, f"{name}: expected a hardware CPU cycles event named cycles:u")
    # perf prints the perf_event_attr union with braces around both names.
    # Parse the entire row so a second spelling cannot conceal a contradiction.
    attribute = re.compile(r"\s*(\{\s*sample_period\s*,\s*sample_freq\s*\}|[a-z][a-z0-9_]*):"
                           r"\s*([^,{}]+?)\s*(?:,|$)")
    attrs = {}
    offset = 0
    for match in attribute.finditer(event[1]):
        cpu.require(match.start() == offset, f"{name}: malformed perf event attributes")
        offset = match.end()
        field, value = match.groups()
        if field.startswith("{"):
            field = "sample_period"
        cpu.require(field not in attrs, f"{name}: duplicate perf event attribute {field}")
        attrs[field] = value.strip()
    cpu.require(offset == len(event[1]) and not event[1].endswith(","),
                f"{name}: malformed perf event attributes")
    cpu.require(attrs.get("type") == "0 (PERF_TYPE_HARDWARE)"
                and attrs.get("config") == "0 (PERF_COUNT_HW_CPU_CYCLES)",
                f"{name}: expected a hardware CPU cycles event")
    cpu.require(attrs.get("sample_period") == str(PERIOD) and attrs.get("freq", "0") == "0"
                and "sample_freq" not in attrs, f"{name}: expected fixed sample period {PERIOD}")
    fields = attrs.get("sample_type", "").split("|")
    cpu.require({"IP", "TID", "TIME", "PERIOD"} <= set(fields) and len(set(fields)) == len(fields)
                and all(re.fullmatch(r"[A-Z][A-Z0-9_]*", field) for field in fields),
                f"{name}: expected IP, TID, TIME and PERIOD sample fields")
    cpu.require(attrs.get("exclude_kernel") == attrs.get("exclude_hv") == "1"
                and attrs.get("exclude_user", "0") == attrs.get("exclude_host", "0") == "0",
                f"{name}: invalid cycles:u privilege filters")
    cpu.require(attrs.get("use_clockid") == attrs.get("clockid") == "1",
                f"{name}: expected a monotonic perf event clock")
    return events[0]


def check_legacy_perf_command(argv, pid, disagreement):
    # The command, if retained, must explicitly describe the same target and
    # event as the sampler and evlist. Legacy paths and sleep times vary.
    aliases = {"--pid": "-p", "--event": "-e", "--count": "-c", "--clockid": "-k",
               "--output": "-o", "--timestamp": "-T", "--period": "-P", "--call-graph": "-g"}
    switches = argv[:argv.index("--")] if "--" in argv else argv
    cpu.require(all(not word.startswith("--") or word.partition("=")[0] in aliases
                    for word in switches), disagreement)
    try:
        options, extra = getopt.getopt(switches, "p:e:c:k:o:TPg",
                                       ["pid=", "event=", "count=", "clockid=", "output=",
                                        "timestamp", "period", "call-graph="])
    except getopt.GetoptError as exc:
        raise ValueError(disagreement) from exc
    values = {aliases.get(key, key): value for key, value in options}
    clock = values.get("-k", "").lower().removeprefix("clock_")
    cpu.require(not extra and len(values) == len(options) and values.get("-p") == str(pid)
                and values.get("-e") == "cycles:u" and values.get("-c") == str(PERIOD)
                and clock in ("mono", "monotonic", "1"), disagreement)


def perf_header_evidence(evidence, name, server, pid, output_path):
    fields = {"clockid": [], "hostname": [], "cmdline": []}
    for line in evidence.lines(name):
        match = re.match(r"\s*#\s*(clockid|hostname|cmdline)\s*:", line)
        if match:
            fields[match[1]].append(line.strip())
    cpu.require(fields["clockid"] == [PERF_CLOCK], f"{name}: expected a monotonic perf clock")
    required = output_path is not None
    recording = {}
    if required or fields["hostname"]:
        cpu.require(len(fields["hostname"]) == 1, f"{name}: expected one perf header hostname")
        host = fields["hostname"][0].partition(":")[2].strip()
        cpu.require(hostname(host) == hostname(server["hostname"]), f"{name}: perf header hostname mismatch")
        recording["hostname"] = host
    if not required and not fields["cmdline"]:
        return recording

    cpu.require(len(fields["cmdline"]) == 1, f"{name}: expected one perf header recording command")
    # perf prints argv separated by spaces. The producer's arguments contain
    # no embedded whitespace, including the allocation paths.
    argv = fields["cmdline"][0].partition(":")[2].split()
    disagreement = f"{name}: perf header recording command disagrees with clock, event or target PID {pid}"
    cpu.require(len(argv) >= 2 and PurePosixPath(argv[0]).name == "perf" and argv[1] == "record",
                disagreement)
    if required:
        options = ["-k", "mono", "-T", "-P", "-c", str(PERIOD), "-e", "cycles:u", "--call-graph", "fp", "-o"]
        output = len(options) + 2
        cpu.require(argv[2:output] == options and argv[output + 1:] == ["-p", str(pid), "--", "sleep", "28"],
                    disagreement)
        cpu.require(argv[output] == str(output_path),
                    f"{name}: perf header output path disagrees with verified service instance (expected {output_path})")
    else:
        check_legacy_perf_command(argv[2:], pid, disagreement)
    recording["argv"] = argv
    return recording


def perf_clock_evidence(evidence, pids, server, perf_dir):
    """Verify the capture bundle's shared host identity and per-recording sidecars."""
    identity = {"boot_id": "case/perf/boot-id", "time_namespace": "case/perf/time-namespace"}
    headers = {capture: f"case/perf/{capture}.header.txt" for capture in pids}
    events = {capture: f"case/perf/{capture}.events.txt" for capture in pids}
    losses = {capture: f"case/perf/{capture}.loss.txt" for capture in pids}
    for name in (*identity.values(), *headers.values(), *events.values(), *losses.values()):
        cpu.require(evidence.path(name).is_file(), f"{name}: missing required perf provenance")

    confirmed = {}
    for field, name in identity.items():
        value = "".join(evidence.lines(name)).strip()
        cpu.require(value == server[field], f"{name}: disagrees with server clock witness")
        confirmed[field] = value
    recordings = {}
    for capture, name in headers.items():
        output = perf_dir / f"{capture}.perf.data" if perf_dir is not None else None
        recording = perf_header_evidence(evidence, name, server, pids[capture], output)
        if recording:
            recordings[capture] = recording
        confirmed[capture] = PERF_CLOCK
        loss = losses[capture]
        cpu.require(not "".join(evidence.lines(loss)), f"{loss}: perf recorded loss or throttling")
    return confirmed, recordings, {capture: perf_event_evidence(evidence, name) for capture, name in events.items()}


def perf_target(evidence, capture, process):
    stat = f"case/perf/{capture}.stat"
    exe = f"case/perf/{capture}.elf.sha256"
    for name in (stat, exe):
        cpu.require(evidence.path(name).is_file(), f"{name}: missing required perf target provenance")
    pid = process["pid"]
    prefix, _, suffix = "".join(evidence.lines(stat)).rpartition(")")
    fields = suffix.split()
    cpu.require(prefix.startswith(f"{pid} (") and len(fields) >= 39 and fields[0] not in ("X", "Z")
                and fields[19] == str(process["start_ticks"]), f"{stat}: perf target PID or generation mismatch")
    sums = list(evidence.lines(exe))
    cpu.require(sums == [f"{process['sha256']}  /proc/{pid}/exe\n"],
                f"{exe}: perf target executable differs from independent software pin")
    return {key: process[key] for key in ("pid", "start_ticks", "exe", "sha256")}


def perf_counts(evidence, name, members, lo, hi):
    pid = next(iter(members.values()))["pid"]
    counts = Counter()
    diagnostics = dict.fromkeys(("foreign_pid_rows", "target_rows_outside_cut"), 0)
    before = after = previous = None
    for number, line in enumerate(evidence.lines(name), 1):
        label = f"{name}:{number}"
        cpu.require(line.endswith("\n"), f"{label}: incomplete perf row")
        if not line.strip():
            continue
        row = SAMPLE.fullmatch(line.rstrip())
        cpu.require(row is not None, f"{label}: malformed perf row")
        tgid, tid, period = (int(row[key]) for key in ("pid", "tid", "period"))
        stamp = int(row["sec"]) * NS + int(row["nsec"])
        cpu.require(min(tgid, tid, stamp) > 0, f"{label}: invalid perf fields")
        cpu.require(period == PERIOD, f"{label}: unexpected perf cycle period")
        cpu.require(previous is None or stamp >= previous, f"{label}: nonmonotonic perf timestamps")
        previous = stamp
        leaf, dso = split_location(row["location"], label)
        if tgid != pid:
            diagnostics["foreign_pid_rows"] += 1
            continue
        cpu.require(str(tid) in members, f"{label}: perf TID disagrees with sampled process identity")
        if stamp <= lo or stamp >= hi:
            diagnostics["target_rows_outside_cut"] += 1
            if stamp <= lo:
                before = stamp
            elif after is None:
                after = stamp
            continue
        counts[members[str(tid)]["role"], row["misc"][0], dso, leaf] += 1
    cpu.require(before is not None and after is not None,
                f"{name}: PID {pid} does not prove perf capture coverage at both cuts")
    return counts, {"pid": pid, "coverage_server_ns": [before, after], "diagnostics": diagnostics}


def perf_summary(evidence, threads, lo, hi, replies, server, profile, perf_dir):
    names = [f"case/perf/{capture}.samples.txt" for capture in CAPTURES]
    cpu.require(all(evidence.path(name).is_file() for name in names),
                "perf evidence requires both runtime and iokernel captures")
    targets = ({capture: perf_target(evidence, capture, profile[role]) for capture, role in CAPTURES.items()}
               if profile is not None else None)
    roles = {"runtime": {"foreground"}, "iokernel": {"ias_poll", "ias_control"}}
    members = {capture: {tid: member for tid, member in threads.items() if member["role"] in scope}
               for capture, scope in roles.items()}
    pids = {capture: next(iter(group.values()))["pid"] for capture, group in members.items()}
    clock_evidence, recordings, event_evidence = perf_clock_evidence(evidence, pids, server, perf_dir)
    counts = Counter()
    coverage = {}
    for capture, name in zip(CAPTURES, names, strict=True):
        rows, coverage[capture] = perf_counts(evidence, name, members[capture], lo, hi)
        counts.update(rows)

    def sample_summary(samples):
        cycles = samples * PERIOD
        return {"samples": samples, "sampled_cycles": cycles,
                "sampled_cycles_per_validated_reply_bounds": per_reply(cycles, replies)}

    by_role = {role: {"user": [], "nonuser": []} for role in cpu.ROLE_CPUS}
    for (role, mode, dso, leaf), samples in sorted(counts.items()):
        domain = "user" if mode == "U" else "nonuser"
        by_role[role][domain].append({"mode": mode, "dso": dso, "leaf": leaf, **sample_summary(samples)})
    result = {}
    for role, domains in by_role.items():
        domain_totals = {domain: {**sample_summary(sum(row["samples"] for row in leaves)),
                                  "leaves": leaves} for domain, leaves in domains.items()}
        result[role] = {**sample_summary(sum(row["samples"] for row in domain_totals.values())),
                        **domain_totals}
    return {"cycle_period": PERIOD, "server_ns_open_cut": [lo, hi],
            "covered_seconds": (hi - lo) / NS, "roles": result, "capture_evidence": coverage,
            "clock_evidence": clock_evidence, "event_evidence": event_evidence,
            "target_evidence": targets, "recording_headers": recordings,
            "binary_provenance": "pinned target executable hashes" if targets else "unverified legacy targets",
            "loss_or_throttle_records": dict.fromkeys(CAPTURES, 0),
            "symbol_labels": "descriptive decoded labels",
            "cycle_scope": "sum of retained sample periods by reported CPU mode",
            "clock_scope": "witnessed server CLOCK_MONOTONIC confirmed by retained perf provenance"}


def reduce(trial, *, allocation=None, software=None, server_boot=None, server_host=None, client_host=None):
    trial = Path(trial)
    evidence = witness.Evidence(trial / "witness", trial)
    group = evidence.object("case/client/group.json")
    cpu.require(group.get("complete") is True and "error" not in group
                and not group.get("cleanup_unreaped_pids"), "client group did not complete cleanly")
    perf_dir = evidence.path("case/perf")
    has_perf = perf_dir.exists() and any(perf_dir.iterdir())
    binding = {"mode": "legacy", "process_identity": "stable CPU sampler membership"}
    profile = bound_command = server_perf_dir = None
    arguments = {}
    if allocation is None:
        cpu.require(all(value is None for value in (software, server_boot, server_host, client_host)),
                    "software and host pins require --allocation")
        cpu.require(not {"allocation_sha256", "allocation_target", "launch_checked_at", "start_released_at"} & group.keys(),
                    "allocation-bound group requires --allocation and independent pins")
        message = ("perf capture requires a diagnostic physical group" if has_perf
                   else "CPU accounting requires an ordinary physical client group")
        cpu.require(group.get("vm") is False and group.get("diagnostic") is has_perf
                    and group.get("diagnostics", False) is False, message)
        cpu.require(group.get("boot") == cpu.CLIENT_BOOT, "client group boot mismatch")
        service = group.get("service")
        cpu.require(service == ["10.10.1.1", 44251] and type(service[1]) is int,
                    "client group physical service endpoint mismatch")
        expected_clocks = {"client": (cpu.CLIENT_BOOT, None), "server": (cpu.SERVER_BOOT, cpu.SERVER_HOST)}
    else:
        cpu.require(all(value is not None for value in (software, server_boot, server_host, client_host)),
                    "--allocation requires --software, --server-boot, --server-host and --client-host")
        spec = load_allocation(Path(allocation))
        cpu.require(isinstance(spec.target, str) and re.fullmatch(r"junction-[0-9]+", spec.target) is not None,
                    "allocation needs a pinned Junction target")
        cpu.require(str(UUID(server_boot)) == server_boot and server_boot != spec.client_boot_id
                    and hostname(server_host) != hostname(client_host), "invalid physical deployment pins")
        root = PurePosixPath("/users/jahnke") / spec.target
        expected_clocks = {"client": (spec.client_boot_id, client_host), "server": (server_boot, server_host)}
        arguments = evidence.object("case/arguments.json")
        profiling = arguments.get("profile")
        cpu.require(type(profiling) is bool and (profiling or not has_perf),
                    "trial profile flag disagrees with retained perf capture")
        diagnostic = profiling or arguments.get("arm") == "trace"
        cpu.require(group.get("vm") is False and group.get("diagnostics", False) is False,
                    "allocation requires a clean physical client group")
        bound_command = check_bound_group(group, spec, arguments, root, client_host, diagnostic)
        pin_bytes = Path(software).read_bytes()
        pins = witness.json_object(pin_bytes, "software pins")
        receipt = evidence.object("case/service.json")
        check_service(receipt, arguments, spec, root, pins, server_boot)
        if profiling:
            instance = receipt["instance"]
            cpu.require(instance == PurePosixPath(instance).name and instance not in (".", ".."),
                        "invalid service instance for perf output path")
            server_perf_dir = root / "server/cache/services" / instance / "perf"
        processes = evidence.object("case/processes.json")
        profile = bound_profile(receipt, processes, server_host, server_boot)
        binding = {"mode": "allocation", "target": spec.target, "arm": arguments["arm"],
                   "diagnostic": diagnostic, "allocation_sha256": spec.sha256,
                   "software_sha256": hashlib.sha256(pin_bytes).hexdigest(),
                   "process_identity": "launch PID, executable inode and pinned ELF, live start ticks and sampler membership"}
        if "start_ticks" not in receipt:
            binding["runtime_start_ticks_limitation"] = "runtime start ticks are available from the live process record and sampler only"
        has_perf = profiling
    epoch = group.get("start_ns")
    cpu.require(cpu.uint(epoch) and epoch > 0 and cpu.uint(epoch + TOTAL_SECONDS * NS),
                "invalid client group start_ns")
    measurement = (epoch + WARMUP_SECONDS * NS, epoch + TOTAL_SECONDS * NS)
    rows, clocks, trial_id = read_witnesses(evidence, group, expected_clocks, arguments)
    after_start, before_end = server_measurement_cut(rows, *measurement)
    first, last, diagnostics = read_samples(evidence, after_start["server_ns"], before_end["server_ns"], profile)
    server_times = [row["server_ns"] for row in rows]
    start_cut, end_cut = (endpoint_cut(rows, server_times, sample) for sample in (first, last))
    replies = result_counts(evidence, group, measurement, start_cut, end_cut, bound_command)
    diagnostics.update({
        "witness_count": len(rows),
        "reply_counts": {key: value for key, value in replies.items() if key not in ("minimum", "maximum")},
    })
    shortest = last["before_ns"] - first["after_ns"]
    longest = last["after_ns"] - first["before_ns"]
    roles = {role: {"threads": [], "run_ns": 0} for role in cpu.ROLE_CPUS}
    for tid, member in first["threads"].items():
        runtime = roles[member["role"]]
        delta = last["run_ns"][tid] - first["run_ns"][tid]
        runtime["run_ns"] += delta
        runtime["threads"].append({**member, "first_run_ns": first["run_ns"][tid],
                                   "last_run_ns": last["run_ns"][tid]})
    for runtime in roles.values():
        runtime["threads"].sort(key=lambda member: member["tid"])
        runtime["cpu_ns_per_validated_reply_bounds"] = per_reply(runtime["run_ns"], replies)
        runtime["cpu_seconds_per_covered_second_bounds"] = [runtime["run_ns"] / longest,
                                                            runtime["run_ns"] / shortest]
    # The perf endpoints lie in the same server read brackets as the
    # respective schedstat endpoints, so the same reply bounds apply.
    perf = (perf_summary(evidence, first["threads"], first["after_ns"], last["before_ns"],
                         replies, clocks["server"], profile, server_perf_dir) if has_perf else None)
    return {
        "version": 1,
        "trial_id": trial_id,
        "binding": binding,
        "clock": witness.CLOCK,
        "boot_ids": {role: identity["boot_id"] for role, identity in clocks.items()},
        "clock_identities": {role: {key: identity[key] for key in ("hostname", "pid", "time_namespace")}
                             for role, identity in clocks.items()},
        "client_group_start_ns": epoch,
        "client_measurement_ns_half_open": list(measurement),
        "server_measurement_interior_witnesses": [after_start, before_end],
        "start_cut": start_cut,
        "end_cut": end_cut,
        "validated_reply_count_bounds": [replies["minimum"], replies["maximum"]],
        "covered_seconds_midpoint": (shortest + longest) / (2 * NS),
        "covered_seconds_bounds": [shortest / NS, longest / NS],
        "cpu_roles": roles,
        "perf": perf,
        "diagnostics": diagnostics,
        "source_sha256": {
            name.replace("collection/", "witness/", 1) if name.startswith("collection/")
            else name.removeprefix("case/"): info["sha256"]
            for name, info in evidence.fingerprints.items()
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("--allocation", type=Path, help="independent pinned client allocation JSON")
    parser.add_argument("--software", type=Path, help="independent software path-to-SHA-256 JSON")
    parser.add_argument("--server-boot", help="server boot ID from the pinned clock deployment")
    parser.add_argument("--server-host", help="physical server hostname from the pinned deployment")
    parser.add_argument("--client-host", help="physical client hostname from the pinned deployment")
    parser.add_argument("--output", required=True, type=Path, help="new JSON summary file")
    args = parser.parse_args()
    try:
        witness.write_json(args.output, reduce(args.trial, allocation=args.allocation, software=args.software,
                                               server_boot=args.server_boot, server_host=args.server_host,
                                               client_host=args.client_host))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        parser.exit(2, f"profile_window: {exc}\n")


if __name__ == "__main__":
    main()

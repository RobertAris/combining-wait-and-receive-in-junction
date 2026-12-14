#!/usr/bin/env python3
"""Attribute a captured phase cut to runtime and iokernel offline."""

import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path
import re
import struct
import tempfile

import profile_witness as witness


ROLES = ("runtime", "iokernel")
NS = 1_000_000_000
PERF_CLOCK = "# clockid: monotonic (1)"
PERF_RECORD_SAMPLE = 9
# perf_event.h layout recorded by attach-perf.sh: IP, TID, TIME, CALLCHAIN, PERIOD.
PROFILE_SAMPLE_TYPE = 0x127
CPU_MODES = {0: '?', 1: 'K', 2: 'U', 3: 'H', 4: 'G', 5: 'g'}
PERF_LOSS_TYPES = {2: "LOST", 5: "THROTTLE", 6: "UNTHROTTLE", 13: "LOST_SAMPLES"}
BRACKET_FIELDS = ("monotonic_before_ns", "monotonic_after_ns")
TRACE_FIELDS = ("pid", "starttime", "utime", "stime")
SAMPLE = re.compile(
    r"\s*(?P<pid>[0-9]+)/(?P<tid>[0-9]+)\s+(?P<misc>[UKHGg?][A-Za-z]*)\s+"
    r"(?P<sec>[0-9]+)\.(?P<nsec>[0-9]{9}):\s+(?P<period>[0-9]+)\s+"
    r"(?P<ip>[0-9a-fA-F]+)\s+(?P<location>.+)"
)
LOSS_RECORD = re.compile(r"\bPERF_RECORD_(LOST_SAMPLES|LOST|UNTHROTTLE|THROTTLE)\b")


def check_bounds(lo_ns, hi_ns):
    witness.integer(lo_ns, "lower bound")
    witness.integer(hi_ns, "upper bound", lo_ns + 1)


def split_location(location, label):
    # The final parenthesized group is the DSO. Both demangled symbols and
    # DSO names can contain parentheses.
    depth = 0
    if location.endswith(")"):
        for index in range(len(location) - 1, 0, -1):
            char = location[index]
            if char == ")":
                depth += 1
            elif char == "(":
                depth -= 1
                if depth == 0:
                    symbol, dso = location[:index].strip(), location[index + 1:-1].strip()
                    if location[index - 1].isspace() and symbol and dso:
                        return symbol, dso
                    break
    raise ValueError(f"{label}: missing or malformed symbol/DSO")


def sample_counts(lines, path, pid, lo_ns, hi_ns, *, raw_samples=None):
    check_bounds(lo_ns, hi_ns)
    witness.integer(pid, "sample TGID", 1)
    counts = dict.fromkeys((
        "samples", "period", "outside_samples", "outside_period", "foreign_samples",
        "foreign_period", "unknown_samples", "unknown_period", "non_user_samples",
        "non_user_period",
    ), 0)
    symbol_samples = Counter()
    symbol_periods = Counter()
    lower = upper = None
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        label = f"{path}:{number}"
        match = SAMPLE.fullmatch(line.rstrip())
        if match is None or not line.endswith("\n"):
            raise ValueError(f"{label}: malformed or incomplete perf sample")
        tgid, tid, period = (int(match[key]) for key in ("pid", "tid", "period"))
        if min(tgid, tid, period) <= 0:
            raise ValueError(f"{label}: expected positive PID, TID and period")
        time_ns = int(match["sec"]) * NS + int(match["nsec"])
        if raw_samples is not None:
            key = (tgid, tid, time_ns, period, int(match["ip"], 16), match["misc"][0])
            if key not in raw_samples:
                raise ValueError(f"{label}: decoded sample has no matching raw PERF_RECORD_SAMPLE")
            raw_samples[key] -= 1
            if not raw_samples[key]:
                del raw_samples[key]
        symbol, dso = split_location(match["location"], label)
        if tgid != pid:
            counts["foreign_samples"] += 1
            counts["foreign_period"] += period
            continue
        if time_ns <= lo_ns or time_ns >= hi_ns:
            counts["outside_samples"] += 1
            counts["outside_period"] += period
            if time_ns <= lo_ns:
                lower = time_ns if lower is None else max(lower, time_ns)
            else:
                upper = time_ns if upper is None else min(upper, time_ns)
            continue
        counts["samples"] += 1
        counts["period"] += period
        if symbol == "[unknown]" or dso == "[unknown]":
            counts["unknown_samples"] += 1
            counts["unknown_period"] += period
        if not match["misc"].startswith("U"):
            counts["non_user_samples"] += 1
            counts["non_user_period"] += period
        symbol_samples[dso, symbol] += 1
        symbol_periods[dso, symbol] += period

    if raw_samples:
        raise ValueError(f"{path}: {sum(raw_samples.values())} raw samples have no decoded row")
    if lower is None or upper is None:
        raise ValueError(f"{path}: TGID {pid} has no sample coverage bracketing both cut bounds")
    if not counts["samples"]:
        raise ValueError(f"{path}: TGID {pid} has no strictly interior samples")
    return {
        **counts,
        "coverage_before_or_at_lo_ns": lower,
        "coverage_at_or_after_hi_ns": upper,
        "unknown_period_share": counts["unknown_period"] / counts["period"],
        "non_user_period_share": counts["non_user_period"] / counts["period"],
        "symbols": [
            {"dso": dso, "symbol": symbol, "samples": symbol_samples[dso, symbol],
             "period": period}
            for (dso, symbol), period in sorted(
                symbol_periods.items(), key=lambda item: (-item[1], item[0])
            )
        ],
    }


def summarize_samples(path, pid, lo_ns, hi_ns):
    """Summarize leaf samples for a process, including samples from its other TIDs."""
    with Path(path).open(encoding="utf-8") as source:
        return sample_counts(source, path, pid, lo_ns, hi_ns)


def ns_ratio(numerator, denominator):
    whole, remainder = divmod(numerator, denominator)
    return numerator / denominator if remainder else whole


def host_trace_sample(host_samples, stage):
    label = f"host {stage} sample"
    snapshot = witness.require_object(host_samples.get(stage), label)
    samples = {role: witness.require_object(snapshot.get(role), f"{label} {role}")
               for role in ROLES}
    before = witness.integer(samples["runtime"].get("stat_read_before_ns"),
                             f"{label} runtime stat_read_before_ns")
    after = witness.integer(samples["iokernel"].get("stat_read_after_ns"),
                            f"{label} iokernel stat_read_after_ns", before)
    expected = {"monotonic_before_ns": before, "monotonic_after_ns": after}
    for role, sample in samples.items():
        expected[role] = {field: witness.integer(sample.get(field), f"{label} {role} {field}")
                          for field in TRACE_FIELDS}
    return expected


def check_trace_sample(row, expected, stage, path):
    if any(row[field] != expected[field] for field in BRACKET_FIELDS):
        raise ValueError(f"{path}: trace {stage} bracket differs from host {stage} sample")
    for role in ROLES:
        for field in TRACE_FIELDS:
            if row[role][field] != expected[role][field]:
                raise ValueError(f"{path}: trace {stage} {role} {field} differs from host {stage} sample")


def tick_counts(lines, path, ids, lo_ns, hi_ns, hz, *, host_samples=None):
    check_bounds(lo_ns, hi_ns)
    witness.integer(hz, "clock_ticks_per_second", 1)
    ids = witness.require_object(ids, "process identities")
    expected = {}
    for role in ROLES:
        identity = witness.require_object(ids.get(role), f"{role} identity")
        expected[role] = (witness.integer(identity.get("pid"), f"{role} PID", 1),
                          witness.integer(identity.get("starttime"), f"{role} starttime"))
    if expected["runtime"][0] == expected["iokernel"][0]:
        raise ValueError("runtime and iokernel must be distinct processes")

    expected_start = start_bracket = None
    if host_samples is not None:
        expected_start = host_trace_sample(host_samples, "start")
        start_bracket = tuple(expected_start[field] for field in BRACKET_FIELDS)

    first = last = readiness_row = start_row = previous = None
    count = 0
    for number, line in enumerate(lines, 1):
        label = f"{path}:{number}"
        if not line.endswith("\n"):
            raise ValueError(f"{label}: incomplete CPU trace row")
        row = witness.json_object(line, label)
        before = witness.integer(row.get("monotonic_before_ns"), f"{label} bracket start")
        after = witness.integer(row.get("monotonic_after_ns"), f"{label} bracket end", before)
        if previous is None:
            readiness_row = row
        else:
            prev_before = previous["monotonic_before_ns"]
            prev_after = previous["monotonic_after_ns"]
            if before < prev_after or before + after <= prev_before + prev_after:
                raise ValueError(f"{label}: CPU trace brackets overlap or fail to advance")
        for role in ROLES:
            sample = witness.require_object(row.get(role), f"{label} {role}")
            pid = witness.integer(sample.get("pid"), f"{label} {role} PID", 1)
            starttime = witness.integer(sample.get("starttime"), f"{label} {role} starttime")
            if (pid, starttime) != expected[role]:
                raise ValueError(f"{label}: {role} PID or starttime differs from observer identity")
            for field in ("utime", "stime"):
                value = witness.integer(sample.get(field), f"{label} {role} {field}")
                if previous is not None and value < previous[role][field]:
                    raise ValueError(f"{label}: {role} {field} counter moved backwards")
        if (before, after) == start_bracket:
            check_trace_sample(row, expected_start, "start", label)
            start_row = row
        previous = row
        if lo_ns < before <= after < hi_ns:
            if first is None:
                first = row
            last = row
            count += 1

    if host_samples is not None:
        # Strict bracket advancement rules out duplicate matches.
        if start_row is None or start_row is readiness_row or start_row is previous:
            raise ValueError(f"{path}: expected a row matching host start sample between readiness and end")
        check_trace_sample(readiness_row, host_trace_sample(host_samples, "readiness"),
                           "readiness", path)
        check_trace_sample(previous, host_trace_sample(host_samples, "end"), "end", path)
    if count < 2:
        raise ValueError(f"{path}: need at least two wholly interior CPU trace brackets")
    first_bracket = {field: first[field] for field in BRACKET_FIELDS}
    last_bracket = {field: last[field] for field in BRACKET_FIELDS}
    # Subtract doubled midpoints before division to preserve half-ns increments.
    twice_wall_ns = sum(last_bracket.values()) - sum(first_bracket.values())
    result = {}
    for role in ROLES:
        utime_ticks = last[role]["utime"] - first[role]["utime"]
        stime_ticks = last[role]["stime"] - first[role]["stime"]
        tick_delta = utime_ticks + stime_ticks
        result[role] = {
            "samples": count,
            "hz": hz,
            "first_bracket": first_bracket,
            "last_bracket": last_bracket,
            "first_counters": first[role],
            "last_counters": last[role],
            "utime_ticks": utime_ticks,
            "stime_ticks": stime_ticks,
            "tick_delta": tick_delta,
            "cpu_ns": ns_ratio(tick_delta * NS, hz),
            "twice_wall_ns": twice_wall_ns,
            "wall_ns": ns_ratio(twice_wall_ns, 2),
            "cpu_fraction": (2 * tick_delta * NS) / (hz * twice_wall_ns),
            "tick_rounding_error_lt_ticks": 2,
            "tick_rounding_error_lt_ns": ns_ratio(2 * NS, hz),
        }
    return result


def summarize_ticks(path, ids, lo_ns, hi_ns, hz):
    """Account Linux process ticks between wholly interior sequential snapshots."""
    with Path(path).open(encoding="utf-8") as source:
        return tick_counts(source, path, ids, lo_ns, hi_ns, hz)


def process_identity(record, role, label):
    label = f"{label} {role}"
    value = witness.require_object(record.get(role), label)
    pid = witness.integer(value.get("pid"), f"{label} PID", 1)
    tgid = witness.integer(value.get("tgid"), f"{label} TGID", 1)
    if pid != tgid:
        raise ValueError(f"{label}: PID must identify a thread group leader")
    exe = witness.require_object(value.get("exe"), f"{label} executable")
    return {
        "pid": pid,
        "tgid": tgid,
        "starttime": witness.integer(value.get("starttime"), f"{label} starttime"),
        "exe": {
            "device": witness.integer(exe.get("device"), f"{label} executable device"),
            "inode": witness.integer(exe.get("inode"), f"{label} executable inode", 1),
        },
    }


def require_zero(value, label):
    if witness.integer(value, label) != 0:
        raise ValueError(f"{label}: nonzero exit status {value}")


def verify_window(evidence, case, collection):
    saved = evidence.object("profile/window.json")
    metadata = evidence.object("collection/metadata.json")
    status = evidence.object("collection/status.json")
    execution = evidence.object("case/execution.json")
    exits = witness.require_object(status.get("exits"), "witness exits")
    for role in witness.ROLES:
        require_zero(exits.get(role), f"witness {role} exit")
        identity = witness.require_object(metadata.get(role), f"witness {role} identity")
        if identity.get("clock") != witness.CLOCK:
            raise ValueError(f"witness {role} clock is not {witness.CLOCK}")
    with tempfile.TemporaryDirectory(prefix="profile-cut-") as temporary:
        output = Path(temporary) / "window.json"
        witness.cut(argparse.Namespace(case=case, collection=collection, output=output))
        replayed = witness.json_object(output.read_bytes(), "replayed window")
    # JSON comparison also distinguishes booleans and floats from integers.
    if json.dumps(saved, sort_keys=True) != json.dumps(replayed, sort_keys=True):
        raise ValueError("saved window disagrees with exact witness cut replay")
    witness.nonempty_string(replayed.get("case_id"), "window case_id")
    hashes = replayed["source_sha256"]
    for name in ("collection/metadata.json", "collection/status.json", "case/execution.json"):
        if evidence.fingerprints[name]["sha256"] != hashes[name]:
            raise ValueError(f"{name}: changed during witness cut replay")
    return replayed, metadata["server"], execution


def check_capture_clock(evidence, server):
    for field, filename in (("boot_id", "boot-id"), ("time_namespace", "time-namespace")):
        value = witness.nonempty_string(server.get(field), f"witness server {field}")
        name = f"profile/capture/{filename}"
        capture_value = "".join(evidence.lines(name)).strip()
        if capture_value != value:
            raise ValueError(f"{name}: disagrees with witness server {field}")


def capture_exit(evidence, filename):
    name = f"profile/capture/{filename}"
    receipt = "".join(evidence.lines(name)).strip()
    if not re.fullmatch(r"[0-9]+", receipt):
        raise ValueError(f"{name}: malformed exit receipt")
    require_zero(int(receipt), name)


def inspect_perf_data(path):
    # perf record -o writes a regular PERFILE2 header with a 256-bit feature
    # bitmap. The feature section table follows the event data section.
    digest = hashlib.sha256()
    samples = Counter()
    loss_counts = dict.fromkeys(PERF_LOSS_TYPES.values(), 0)
    with path.open("rb") as source:
        header = source.read(104)
        byte_order = {b"PERFILE2": "<", b"2ELIFREP": ">"}.get(header[:8])
        if len(header) != 104 or byte_order is None:
            raise ValueError(f"{path}: incomplete or invalid perf data header")
        header_size, attrs_offset, attrs_size, data_offset, data_size = struct.unpack_from(
            f"{byte_order}Q8xQQQQ", header, 8
        )
        size = source.seek(0, 2)
        if not (len(header) <= header_size <= attrs_offset and attrs_size > 0
                and attrs_offset + attrs_size <= data_offset and 0 < data_size <= size - data_offset):
            raise ValueError(f"{path}: empty or truncated perf attributes or data section")
        entry_size = struct.unpack_from(f"{byte_order}Q", header, 16)[0]
        if entry_size != attrs_size or entry_size < 112:
            raise ValueError(f"{path}: expected a single cycles:u perf attribute")
        source.seek(attrs_offset)
        attr = source.read(96)
        event_type, attr_size, config, _, sample_type = struct.unpack_from(f"{byte_order}IIQQQ", attr)
        clock_id = struct.unpack_from(f"{byte_order}i", attr, 92)[0]
        flags = struct.unpack_from(f"{byte_order}Q", attr, 40)[0]
        def flag(index):
            return bool(flags & (1 << (index if byte_order == "<" else 63 - index)))
        if not (96 <= attr_size <= entry_size - 16 and event_type == config == 0
                and sample_type == PROFILE_SAMPLE_TYPE and clock_id == 1
                and not flag(4) and flag(5) and flag(6) and flag(25)):
            raise ValueError(f"{path}: unexpected hardware event, sample layout or capture clock")

        # Hash the same record bytes whose framing and count are validated.
        source.seek(len(header))
        digest.update(header)
        remaining = data_offset - len(header)
        while remaining:
            chunk = source.read(min(remaining, 1024 * 1024))
            if not chunk:
                raise ValueError(f"{path}: truncated before perf data section")
            digest.update(chunk)
            remaining -= len(chunk)

        features_offset = data_offset + data_size
        record_header = struct.Struct(f"{byte_order}IHH")
        sample_prefix = struct.Struct(f"{byte_order}QIIQQQ")
        offset = data_offset
        while offset < features_offset:
            remaining = features_offset - offset
            record = source.read(min(record_header.size, remaining))
            if len(record) != record_header.size:
                raise ValueError(f"{path}: incomplete perf record header at offset {offset}")
            kind, misc, length = record_header.unpack(record)
            if not record_header.size <= length <= remaining:
                raise ValueError(f"{path}: invalid perf record length {length} at offset {offset}")
            payload = source.read(length - record_header.size)
            if len(payload) != length - record_header.size:
                raise ValueError(f"{path}: truncated perf record at offset {offset}")
            digest.update(record)
            digest.update(payload)
            if kind == PERF_RECORD_SAMPLE:
                if len(payload) < sample_prefix.size or (misc & 7) not in CPU_MODES:
                    raise ValueError(f"{path}: invalid sample at offset {offset}")
                ip, pid, tid, timestamp, period, chain_length = sample_prefix.unpack_from(payload)
                if sample_prefix.size + chain_length * 8 != len(payload):
                    raise ValueError(f"{path}: invalid callchain length at offset {offset}")
                samples[pid, tid, timestamp, period, ip, CPU_MODES[misc & 7]] += 1
            elif kind in PERF_LOSS_TYPES:
                loss_counts[PERF_LOSS_TYPES[kind]] += 1
            offset += length

        table_size = 16 * int.from_bytes(header[72:], "little").bit_count()
        sections = source.read(table_size)
        if len(sections) != table_size:
            raise ValueError(f"{path}: truncated perf feature section table")
        for offset, length in struct.iter_unpack(f"{byte_order}QQ", sections):
            if offset < features_offset + table_size or offset + length > size:
                raise ValueError(f"{path}: truncated or invalid perf feature section")
        digest.update(sections)
        hashed_size = features_offset + table_size
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
            hashed_size += len(chunk)
        if hashed_size != size:
            raise ValueError(f"{path}: perf data file size changed during inspection")
    return digest.hexdigest(), samples, loss_counts


def perf_event(lines, path):
    events = [line.strip() for line in lines if line.strip()]
    if len(events) != 1 or not events[0].startswith("cycles:u:"):
        raise ValueError(f"{path}: expected one cycles:u event")
    attrs = {}
    for field, value in re.findall(r"(?:^|,)\s*([a-z_]+):\s*([^,]*)",
                                   events[0].removeprefix("cycles:u:")):
        if field in attrs:
            raise ValueError(f"{path}: duplicate perf event attribute {field}")
        attrs[field] = value.strip()
    for field, value in (
        ("type", "0 (PERF_TYPE_HARDWARE)"),
        ("config", "0 (PERF_COUNT_HW_CPU_CYCLES)"),
        ("exclude_kernel", "1"),
        ("use_clockid", "1"),
        ("clockid", "1"),
    ):
        if attrs.get(field) != value:
            raise ValueError(f"{path}: cycles:u event requires {field}: {value}")
    if attrs.get("exclude_user", "0") != "0":
        raise ValueError(f"{path}: cycles:u event excludes user samples")
    required = {"IP", "TID", "TIME", "PERIOD"}
    if not required.issubset(attrs.get("sample_type", "").split("|")):
        raise ValueError(f"{path}: cycles:u event lacks required sample fields")
    return events[0]


def summarize_role(evidence, role, identity, bounds, ticks, raw_samples, raw_loss_counts):
    base = f"profile/capture/{role}"
    header_name = f"{base}.header.txt"
    clocks = [line.strip() for line in evidence.lines(header_name)
              if re.match(r"\s*#\s*clockid:", line)]
    if clocks != [PERF_CLOCK]:
        raise ValueError(f"{header_name}: expected exactly {PERF_CLOCK!r}")
    event_name = f"{base}.events.txt"
    event = perf_event(evidence.lines(event_name), event_name)
    sample_name = f"{base}.samples.txt"
    raw_sample_records = sum(raw_samples.values())
    perf = sample_counts(evidence.lines(sample_name), sample_name, identity["pid"], *bounds,
                         raw_samples=raw_samples)

    loss_name = f"{base}.loss-throttle.txt"
    loss_counts = dict.fromkeys(PERF_LOSS_TYPES.values(), 0)
    loss_records = []
    for number, line in enumerate(evidence.lines(loss_name), 1):
        match = LOSS_RECORD.search(line)
        if match is None or not line.endswith("\n"):
            raise ValueError(f"{loss_name}:{number}: malformed or incomplete perf record")
        loss_counts[match[1]] += 1
        loss_records.append(line.rstrip("\n"))
    for kind, raw_count in raw_loss_counts.items():
        if loss_counts[kind] != raw_count:
            raise ValueError(f"{loss_name}: {raw_count} raw PERF_RECORD_{kind} records, "
                             f"{loss_counts[kind]} decoded diagnostic records")
    diagnostics = {
        "scope": "whole perf capture",
        "exit": 0,
        "event_attributes": event,
        "clock_header": PERF_CLOCK,
        "raw_sample_records": raw_sample_records,
        "decode_log": "".join(evidence.lines(f"{base}.decode.log")),
        "loss_throttle_record_counts": loss_counts,
        "loss_throttle_records": loss_records,
    }
    return {"identity": identity, "perf": perf, "ticks": ticks, "diagnostics": diagnostics}


def summarize(case, profile):
    collection = profile / "witness"
    evidence = witness.Evidence(collection, case)
    evidence.roots["profile"] = profile
    window, server, execution = verify_window(evidence, case, collection)
    check_capture_clock(evidence, server)
    for filename in ("driver.exit", *(f"{role}.capture.exit" for role in ROLES)):
        capture_exit(evidence, filename)

    host_path = "server/host.json"
    host_name = f"case/{host_path}"
    host = evidence.object(host_name)
    artifacts = witness.require_object(execution.get("artifacts"), "execution artifacts")
    saved_host = witness.require_object(artifacts.get(host_path), f"{host_path} fingerprint")
    actual_host = evidence.fingerprints[host_name]
    size = witness.integer(saved_host.get("bytes"), f"{host_path} fingerprint byte count", 1)
    if size != actual_host["bytes"] or saved_host.get("sha256") != actual_host["sha256"]:
        raise ValueError(f"{host_path} does not match the execution artifact fingerprint")
    witness.require_success(host, "server observer")
    require_zero(host.get("returncode"), "server observer runtime exit")
    if host.get("trace_complete") is not True or host.get("log_complete") is not True:
        raise ValueError("server observer reports an incomplete CPU trace or log")
    trace_period_ms = witness.integer(host.get("trace_period_ms"), "trace_period_ms", 1)
    hz = witness.integer(host.get("clock_ticks_per_second"), "clock_ticks_per_second", 1)
    observer = evidence.object("case/server/processes.json")
    capture = evidence.object("profile/capture/processes.json")
    host_samples = witness.require_object(host.get("samples"), "host samples")
    readiness = witness.require_object(host_samples.get("readiness"), "host readiness sample")
    ids = {}
    for role in ROLES:
        identity = process_identity(observer, role, "observer processes")
        if identity != process_identity(capture, role, "capture processes"):
            raise ValueError(f"{role}: observer and capture process identities disagree")
        if identity != process_identity(readiness, role, "host readiness sample"):
            raise ValueError(f"{role}: observer process identity differs from host readiness")
        ids[role] = identity

    bounds = window["lo_ns"], window["hi_ns"]
    trace_name = "case/server/cpu-trace.jsonl"
    ticks = tick_counts(evidence.lines(trace_name), trace_name, ids, *bounds, hz,
                        host_samples=host_samples)
    roles = {}
    raw_hashes = {}
    for role in ROLES:
        name = f"profile/capture/{role}.perf.data"
        raw_hashes[name], raw_samples, raw_loss_counts = inspect_perf_data(evidence.path(name))
        roles[role] = summarize_role(evidence, role, ids[role], bounds, ticks[role],
                                     raw_samples, raw_loss_counts)
    hashes = {**window["source_sha256"],
              **{name: info["sha256"] for name, info in evidence.fingerprints.items()},
              **raw_hashes}
    return {
        "case_id": window["case_id"],
        "lo_ns": bounds[0],
        "hi_ns": bounds[1],
        "clock": window["clock"],
        "witness_mode": window["mode"],
        "server_boot_id": server["boot_id"],
        "server_time_namespace": server["time_namespace"],
        "hz": hz,
        "trace_period_ms": trace_period_ms,
        "roles": roles,
        "source_sha256": hashes,
        "scopes": {
            "collection_paths": "relative to profile/witness",
            "perf": "TGID leaf samples strictly inside the cut, weighted by cycles:u period",
            "outside": "same-TGID samples at or outside the cut boundaries",
            "foreign": "samples from any other TGID anywhere in the capture",
            "unknown": "retained samples with an unknown symbol or DSO",
            "non_user": "retained non-user misc tags in cycles:u, possibly also unknown. "
                        "Use the observer system ticks for process kernel CPU accounting.",
            "ticks": "process user and system tick deltas between the first and last wholly "
                     "interior sequential sampling brackets, divided by midpoint elapsed time "
                     "for CPU fraction. Read timing adds uncertainty beyond tick rounding.",
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--case", type=Path, metavar="DIR", required=True)
    parser.add_argument("--profile", type=Path, metavar="DIR", required=True)
    parser.add_argument("--output", type=Path, metavar="NEWFILE", required=True)
    args = parser.parse_args(argv)
    try:
        witness.write_json(args.output, summarize(args.case, args.profile))
    except (OSError, ValueError, OverflowError, csv.Error) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()

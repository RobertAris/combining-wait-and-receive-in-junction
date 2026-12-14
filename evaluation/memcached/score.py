"""Score one 4-second warmup and 8-second measurement from MCUSR1/MCRES1 files.

Cohort counts and latency samples use requests due in the measurement window.
Wall-second counts use event timestamps from all requests. Backlog at a cutoff
includes events strictly before it, beginning with arrivals during warmup.
"""

import argparse
import hashlib
import json
import re
import struct
from pathlib import Path

import numpy as np


NS = 1_000_000_000
WARMUP = 4
MEASUREMENT = 8
DURATION_NS = (WARMUP + MEASUREMENT) * NS
DRAIN_NS = 2 * NS
PLAN_HEADER = struct.Struct("<8sIIIIQ")
RESULT_HEADER = struct.Struct("<8sQ")
PLAN = np.dtype({
    "names": ["due", "ordinal", "conn", "key", "op"],
    "formats": ["<u8", "<u4", "<u2", "<u2", "u1"],
    "offsets": [0, 8, 12, 14, 16],
    "itemsize": 24,
})
RESULT = np.dtype({
    "names": ["attempt", "written", "reply", "status"],
    "formats": ["<u8", "<u8", "<u8", "u1"],
    "offsets": [0, 8, 16, 24],
    "itemsize": 32,
})


def _read_bytes(path):
    try:
        return path.read_bytes()
    except OSError as error:
        raise ValueError(f"{path}: cannot read required input: {error.strerror}") from error


def _unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError(f"duplicate JSON field {key!r}")
        fields[key] = value
    return fields


def _read_manifest(path):
    raw = _read_bytes(path)
    try:
        fields = json.loads(raw, object_pairs_hook=_unique_fields)
    except ValueError as error:
        raise ValueError(f"{path}: invalid JSON: {error}") from error
    if not isinstance(fields, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return fields, hashlib.sha256(raw).hexdigest()


def _integer(fields, key, minimum, maximum, label):
    value = fields.get(key)
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{label}: {key} must be an integer in [{minimum}, {maximum}]")
    return value


def _check_digest(expected, actual, label):
    if not isinstance(expected, str) or re.fullmatch(r"[0-9a-f]{64}", expected) is None:
        raise ValueError(f"{label}: missing or invalid SHA-256 digest")
    if actual != expected:
        raise ValueError(f"{label}: SHA-256 digest mismatch")


def _record_count(size, header, dtype, path):
    if size < header.size:
        raise ValueError(f"{path}: truncated header")
    count, remainder = divmod(size - header.size, dtype.itemsize)
    if remainder:
        raise ValueError(f"{path}: file size violates the {dtype.itemsize}-byte record width")
    return count


def _read_records(path, digest, header, dtype):
    raw = _read_bytes(path)
    _check_digest(digest, hashlib.sha256(raw).hexdigest(), path)
    count = _record_count(len(raw), header, dtype, path)
    return header.unpack_from(raw), np.frombuffer(raw, dtype, count, header.size)


def _require_rows(invalid, path, message):
    if np.any(invalid):
        raise ValueError(f"{path}: row {int(np.argmax(invalid))} (zero-based): {message}")


def _read_plan(path, digest, shard, shards, sockets, seen):
    header, rows = _read_records(path, digest, PLAN_HEADER, PLAN)
    magic, shard_id, shard_count, socket_count, count, duration = header
    if magic != b"MCUSR1\0\0":
        raise ValueError(f"{path}: expected MCUSR1 magic")
    if (shard_id, shard_count, socket_count) != (shard, shards, sockets):
        raise ValueError(f"{path}: header shard/socket identity differs from the manifest")
    if count != len(rows):
        raise ValueError(f"{path}: header row count {count} differs from file row count {len(rows)}")
    if duration != DURATION_NS:
        raise ValueError(f"{path}: header duration differs from the 12-second manifest")

    due, ordinal, conn = rows["due"], rows["ordinal"], rows["conn"]
    # An arrival exactly at the cutoff contributes to neither wall nor cohort.
    _require_rows(due > DURATION_NS, path, "intended arrival is past the plan end")
    _require_rows(conn >= sockets, path, "connection ID is outside the plan")
    _require_rows(conn.astype(np.uint32) % shards != shard, path, "connection belongs to a different shard")
    _require_rows(rows["key"] >= 4096, path, "key is outside the workload")
    _require_rows(rows["op"] > 1, path, "invalid operation code")
    _require_rows(ordinal >= len(seen), path, "global ordinal is outside the manifest range")
    if np.any(ordinal[1:] <= ordinal[:-1]):
        raise ValueError(f"{path}: global ordinals must strictly increase in plan row order")
    _require_rows(seen[ordinal], path, "global ordinal also occurs in another shard")
    seen[ordinal] = True
    return rows


def _read_result(path, digest, start, due, conn):
    header, rows = _read_records(path, digest, RESULT_HEADER, RESULT)
    if header[0] != b"MCRES1\0\0":
        raise ValueError(f"{path}: expected MCRES1 magic")
    if header[1] != start:
        raise ValueError(f"{path}: monotonic start differs from group.json")
    if len(rows) != len(due):
        raise ValueError(f"{path}: result row count {len(rows)} differs from plan row count {len(due)}")

    attempt, written, reply, status = (rows[name] for name in RESULT.names)
    deadline = start + DURATION_NS + DRAIN_NS
    _require_rows(status > 2, path, "invalid result status")
    _require_rows((attempt != 0) & (attempt < due), path, "send attempt predates intended arrival")
    _require_rows(attempt >= deadline, path, "first send attempt is at or after the drain deadline")
    _require_rows((written != 0) & ((attempt == 0) | (written < attempt)),
                  path, "full write requires an earlier or simultaneous attempt")
    _require_rows((status == 0) != (reply != 0), path, "reply timestamp disagrees with result status")
    _require_rows(reply >= deadline, path, "validated reply is at or after the drain deadline")
    _require_rows((reply != 0) & ((written == 0) | (reply < written)),
                  path, "validated reply requires an earlier or simultaneous full write")

    # The sender finishes each wire write before attempting the next one on
    # the same socket. Its inflight FIFO validates replies in that same order.
    order = np.argsort(conn, kind="stable")
    previous, current = order[:-1], order[1:]
    adjacent = conn[current] == conn[previous]
    send_gap = (attempt[current] != 0) & (
        (written[previous] == 0) | (attempt[current] < written[previous]))
    reply_gap = (reply[current] != 0) & (
        (reply[previous] == 0) | (reply[current] < reply[previous]))
    invalid = adjacent & (send_gap | reply_gap)
    if np.any(invalid):
        row = int(current[invalid].min())
        reason = "validated reply timestamp decreases or follows a missing reply" if reply[row] else "send FIFO violation"
        if send_gap[np.flatnonzero(current == row)[0]]:
            reason = "send attempt precedes previous full write"
        raise ValueError(f"{path}: row {row} (zero-based): {reason} on connection {int(conn[row])}")
    return rows


def _event_bins(timestamps, begin, end):
    # Bin zero carries pre-window events into the measured backlog. Zero-valued
    # missing timestamps are discarded before calculating unsigned differences.
    before = np.count_nonzero((timestamps != 0) & (timestamps < begin))
    wall = timestamps[(timestamps >= begin) & (timestamps < end)]
    indices = ((wall - begin) // NS).astype(np.intp) + 1
    bins = np.bincount(indices, minlength=MEASUREMENT + 1)
    bins[0] = before
    return bins


def _score_shard(due, result, begin, end, totals, events, samples):
    attempt, written, reply, status = (result[name] for name in RESULT.names)
    cohort = (due >= begin) & (due < end)
    attempted = cohort & (attempt != 0)
    fully_written = cohort & (written != 0)
    valid = cohort & (status == 0)
    by_end = np.count_nonzero(valid & (reply < end))

    totals["offered"] += np.count_nonzero(cohort)
    totals["attempted"] += np.count_nonzero(attempted)
    totals["fully_written"] += np.count_nonzero(fully_written)
    totals["attempted_by_end"] += np.count_nonzero(attempted & (attempt < end))
    totals["fully_written_by_end"] += np.count_nonzero(fully_written & (written < end))
    totals["validated_by_end"] += by_end
    totals["drain_valid"] += np.count_nonzero(valid) - by_end
    totals["timeout"] += np.count_nonzero(cohort & (status == 1))
    totals["errors"] += np.count_nonzero(cohort & (status == 2))

    for field, timestamp in (("scheduled", due), ("attempted", attempt), ("written", written), ("completed", reply)):
        events[field] += _event_bins(timestamp, begin, end)

    samples["eventual_latency_us"].append(reply[valid] - due[valid])
    samples["attempt_lag_us"].append(attempt[attempted] - due[attempted])
    samples["attempt_to_write_us"].append(written[fully_written] - attempt[fully_written])
    samples["sent_to_reply_us"].append(reply[valid] - written[valid])


def _percentiles(parts, *populations):
    values = parts[0] if len(parts) == 1 else np.concatenate(parts)
    # Integer nearest ranks avoid floating-point rounding at exact boundaries.
    ranks = [{f"p{p}": (p * size + 99) // 100 - 1 for p in (50, 99)}
             for size in (*populations, len(values))]
    indices = sorted({rank for pair in ranks for rank in pair.values() if 0 <= rank < len(values)})
    if indices:
        values.partition(indices)
    return [{name: int(values[rank]) / 1000 if 0 <= rank < len(values) else None
             for name, rank in pair.items()} for pair in ranks]


def _wall_seconds(events):
    cumulative = {name: counts.cumsum() for name, counts in events.items()}
    rows = []
    for i in range(1, MEASUREMENT + 1):
        row = {name: int(counts[i]) for name, counts in events.items()}
        by_end = {name: int(counts[i]) for name, counts in cumulative.items()}
        row.update(
            second=WARMUP + i - 1, wall_replies=row["completed"],
            backlog_total=by_end["scheduled"] - by_end["completed"],
            backlog_unsent=by_end["scheduled"] - by_end["written"],
            backlog_unattempted=by_end["scheduled"] - by_end["attempted"],
            backlog_awaiting_reply=by_end["written"] - by_end["completed"],
        )
        rows.append(row)
    return rows


def score(plan_dir, client_dir):
    """Validate and score one run, returning a JSON-safe dictionary.

    Primary nearest ranks use all offered requests, with observed drain
    replies and infinity for requests without validated replies. Diagnostic
    ranks use the measured cohort with both timestamps for the named stage.
    The `second` field is the interval's start offset from the recorded start.
    """
    plan_dir, client_dir = Path(plan_dir), Path(client_dir)
    manifest, plan_digest = _read_manifest(plan_dir / "schedule.json")
    group, group_digest = _read_manifest(client_dir / "group.json")
    _check_digest(group.get("plan_sha256"), plan_digest, "group.json plan_sha256 (schedule.json)")
    start = _integer(group, "start_ns", 1, (1 << 64) - 1 - DURATION_NS - DRAIN_NS, "group.json")
    begin, end = start + WARMUP * NS, start + DURATION_NS

    args = manifest.get("arguments")
    if not isinstance(args, dict):
        raise ValueError("schedule.json: missing or invalid arguments object")
    _integer(args, "seconds", WARMUP + MEASUREMENT, WARMUP + MEASUREMENT, "schedule.json arguments")
    shards = _integer(args, "shards", 1, (1 << 32) - 1, "schedule.json arguments")
    sockets = _integer(args, "sockets", 1, 1 << 16, "schedule.json arguments")
    requests = _integer(manifest, "requests", 0, 1 << 32, "schedule.json")
    sets = _integer(manifest, "sets", 0, requests, "schedule.json")
    if _integer(manifest, "gets", 0, requests, "schedule.json") + sets != requests:
        raise ValueError("schedule.json: GET and SET counts do not sum to requests")

    files, group_shards = manifest.get("files"), group.get("shards")
    if not isinstance(files, dict) or len(files) != shards:
        raise ValueError("schedule.json: expected one plan digest per shard")
    if not isinstance(group_shards, list) or len(group_shards) != shards:
        raise ValueError("group.json: expected one result entry per shard")
    result_digests = {}
    for entry in group_shards:
        if not isinstance(entry, dict):
            raise ValueError("group.json: shard entry must be an object")
        shard = _integer(entry, "shard", 0, shards - 1, "group.json shard entry")
        if shard in result_digests:
            raise ValueError(f"group.json: duplicate shard {shard}")
        result_digests[shard] = entry.get("result_sha256")

    # Size the ordinal index only after confirming the manifest's row total.
    row_count = 0
    for shard in range(shards):
        path = plan_dir / f"shard-{shard}.bin"
        if path.name not in files:
            raise ValueError(f"schedule.json: missing digest for {path.name}")
        try:
            size = path.stat().st_size
        except OSError as error:
            raise ValueError(f"{path}: cannot stat required input: {error.strerror}") from error
        row_count += _record_count(size, PLAN_HEADER, PLAN, path)
    if row_count != requests:
        raise ValueError(f"schedule.json: requests={requests}, found {row_count} plan rows")

    # Older/minimal manifests have only per-file hashes. When the unsharded
    # digest is present, reconstruct its exact bytes (including padding).
    global_digest = "schedule_sha256" in manifest
    global_rows = np.empty(requests, dtype=PLAN) if global_digest else None
    global_due = global_rows["due"] if global_digest else np.empty(requests, dtype=np.uint64)
    seen = np.zeros(requests, dtype=bool)
    totals = dict(offered=0, attempted=0, fully_written=0, attempted_by_end=0, fully_written_by_end=0,
                  validated_by_end=0, drain_valid=0, timeout=0, errors=0)
    events = {name: np.zeros(MEASUREMENT + 1, dtype=np.int64)
              for name in ("scheduled", "attempted", "written", "completed")}
    samples = {name: [] for name in
               ("eventual_latency_us", "attempt_lag_us", "attempt_to_write_us", "sent_to_reply_us")}
    observed_sets = 0
    for shard in range(shards):
        path = plan_dir / f"shard-{shard}.bin"
        plan = _read_plan(path, files[path.name], shard, shards, sockets, seen)
        ordinal = plan["ordinal"]
        if global_digest:
            global_rows.view("V24")[ordinal] = plan.view("V24")
        else:
            global_due[ordinal] = plan["due"]
        observed_sets += np.count_nonzero(plan["op"])
        due = plan["due"] + np.uint64(start)
        result = _read_result(client_dir / f"result-{shard}.bin", result_digests[shard],
                              start, due, plan["conn"])
        _score_shard(due, result, begin, end, totals, events, samples)

    if not np.all(seen):
        raise ValueError("schedule.json: missing global ordinal in plan shards")
    if np.any(global_due[1:] < global_due[:-1]):
        raise ValueError("schedule.json: intended arrival decreases in global ordinal order")
    if observed_sets != sets:
        raise ValueError(f"schedule.json: sets={sets}, found {observed_sets} SET records")
    if global_digest or "schedule_sha256" in group:
        actual = hashlib.sha256(memoryview(global_rows)).hexdigest() if global_digest else None
        _check_digest(manifest.get("schedule_sha256"), actual, "schedule.json schedule_sha256")
        if "schedule_sha256" in group:
            _check_digest(group["schedule_sha256"], actual, "group.json schedule_sha256")
    del seen, global_due, global_rows, plan, ordinal, due, result

    totals = {name: int(count) for name, count in totals.items()}
    primary, eventual = _percentiles(samples.pop("eventual_latency_us"), totals["offered"])
    diagnostics = {"eventual_latency_us": eventual}
    for name in tuple(samples):
        diagnostics[name], = _percentiles(samples.pop(name))
    seconds = _wall_seconds(events)
    wall_replies = sum(row["wall_replies"] for row in seconds)
    return dict(
        **totals, start_ns=start, measurement_start_ns=begin, measurement_end_ns=end,
        plan_sha256=plan_digest, group_sha256=group_digest, wall_replies=wall_replies,
        goodput_ops_s=wall_replies / MEASUREMENT, p50_us=primary["p50"], p99_us=primary["p99"],
        seconds=seconds, peak_scheduled_ops_s=max(row["scheduled"] for row in seconds),
        peak_goodput_ops_s=max(row["wall_replies"] for row in seconds), **diagnostics,
        diagnostic_notes={
            "peak": "Peaks are one-second maxima. Wall replies can include work queued earlier.",
            "preparation": "Due to first attempt includes client scheduling and queueing. "
                           "Request preparation has no separate timestamp.",
            "write": "First attempt to full write includes client send progress and socket backpressure.",
            "wire": "Full write to validated reply includes network, server and client receive time.",
            "backlog": "Backlog tracks due requests without a validated reply at each exclusive cutoff, "
                       "including timeouts and errors. Unsent means no full write yet.",
        },
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan_dir", type=Path, metavar="PLAN_DIR")
    parser.add_argument("client_dir", type=Path, metavar="CLIENT_DIR")
    parser.add_argument("output", type=Path, metavar="OUT.json")
    args = parser.parse_args()
    try:
        output = score(args.plan_dir, args.client_dir)
        args.output.write_text(json.dumps(output, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    except (OSError, ValueError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()

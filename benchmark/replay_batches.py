"""Replay diagnostic batch activity from a completed study's local artifacts."""

import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import tempfile


CASE_FIELDS = (
    "id", "block", "variant", "registered", "active", "size", "rate", "warmup", "count",
)
COUNT_FIELDS = (
    "wait_calls", "wait_eintr", "wait_other_errors", "explicit_recv_calls",
    "explicit_recv_eagain", "explicit_recv_eintr", "data_records", "zero_records",
    "error_records", "bytes",
)
SERVER_LOG = "server/server.log"
BATCH_PREFIX = "BATCH_ACTIVITY "


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def parse_json(data, source):
    try:
        return json.loads(data, object_pairs_hook=unique_object)
    except ValueError as error:
        raise ValueError(f"{source}: {error}") from error


def read_json(path):
    return parse_json(path.read_text(encoding="utf-8"), path)


def scheduled_cases(path):
    study = read_json(path)
    cases = study.get("cases") if isinstance(study, dict) else None
    if not isinstance(cases, list) or not cases:
        raise ValueError(f"{path}: expected a nonempty case schedule")

    by_id = {}
    for index, case in enumerate(cases, start=1):
        if not isinstance(case, dict) or not set(CASE_FIELDS) <= case.keys():
            raise ValueError(f"{path}: missing case fields in scheduled case {index}")
        ident = case["id"]
        if (not isinstance(ident, str) or ident in ("", ".", "..")
                or Path(ident).name != ident or "\x00" in ident):
            raise ValueError(f"{path}: invalid scheduled ID {ident!r}")
        if ident in by_id:
            raise ValueError(f"{path}: duplicate scheduled ID {ident!r}")
        if case["variant"] not in ("direct", "wrapper", "native"):
            raise ValueError(f"{path}: {ident}: unknown variant {case['variant']!r}")
        if any(type(case[field]) is not int for field in ("size", "warmup", "count")):
            raise ValueError(f"{path}: {ident}: size, warmup and count must be integers")
        if case["size"] <= 0 or min(case["warmup"], case["count"]) < 0:
            raise ValueError(f"{path}: {ident}: invalid size, warmup or count")
        if case["warmup"] + case["count"] == 0:
            raise ValueError(f"{path}: {ident}: expected at least one echo")
        by_id[ident] = case
    return by_id


def verify_runs(path, cases):
    seen = set()
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        columns = reader.fieldnames or []
        required = {*CASE_FIELDS, "valid"}
        if len(columns) != len(set(columns)) or not required <= set(columns):
            raise ValueError(f"{path}: missing or duplicate CSV columns")
        for row in reader:
            source = f"{path}:{reader.line_num}"
            if None in row or None in row.values():
                raise ValueError(f"{source}: wrong number of CSV fields")
            ident = row["id"]
            if ident not in cases:
                raise ValueError(f"{source}: unexpected case ID {ident!r}")
            if ident in seen:
                raise ValueError(f"{source}: duplicate case ID {ident!r}")
            if row["valid"] != "True":
                raise ValueError(f"{source}: invalid case {ident!r}: {row.get('reason', '')}")
            for field in CASE_FIELDS:
                if row[field] != str(cases[ident][field]):
                    raise ValueError(f"{source}: {ident}: {field} disagrees with schedule")
            seen.add(ident)
    missing = cases.keys() - seen
    if missing:
        raise ValueError(f"{path}: missing case IDs: {', '.join(sorted(missing))}")


def verify_fields(path, case, recorded, fields):
    for field in fields:
        actual = recorded.get(field)
        expected = case[field]
        if type(actual) is not type(expected) or actual != expected:
            raise ValueError(f"{path}: {field} disagrees with schedule")


def verified_log(directory, case):
    path = directory / "case.json"
    recorded = read_json(path)
    if not isinstance(recorded, dict) or not set(CASE_FIELDS) <= recorded.keys():
        raise ValueError(f"{path}: missing case fields")
    verify_fields(path, case, recorded, CASE_FIELDS)

    path = directory / "execution.json"
    receipt = read_json(path)
    if not isinstance(receipt, dict) or receipt.get("complete") is not True:
        raise ValueError(f"{path}: incomplete execution receipt")
    plan = receipt.get("plan")
    if not isinstance(plan, dict) or "id" not in plan:
        raise ValueError(f"{path}: missing execution plan ID")
    verify_fields(path, case, plan, (field for field in CASE_FIELDS if field in plan))
    artifacts = receipt.get("artifacts")
    entry = artifacts.get(SERVER_LOG) if isinstance(artifacts, dict) else None
    if not isinstance(entry, dict):
        raise ValueError(f"{path}: missing {SERVER_LOG} artifact receipt")

    path = directory / SERVER_LOG
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    size = entry.get("bytes")
    if type(size) is not int or size != len(data) or entry.get("sha256") != digest:
        raise ValueError(f"{path}: byte count or SHA-256 disagrees with execution receipt")
    return data, digest


def replay_case(directory, case):
    data, digest = verified_log(directory, case)
    path = directory / SERVER_LOG
    records = [line[len(BATCH_PREFIX):] for line in data.decode("utf-8").splitlines()
               if line.startswith(BATCH_PREFIX)]
    if len(records) != 1:
        raise ValueError(f"{path}: expected exactly one BATCH_ACTIVITY line")
    counts = parse_json(records[0], path)
    if not isinstance(counts, dict) or counts.get("scope") != "whole_echo_loop":
        raise ValueError(f"{path}: expected whole_echo_loop batch activity")
    if counts.keys() & set(CASE_FIELDS):
        raise ValueError(f"{path}: batch activity contains case fields")
    for field in COUNT_FIELDS:
        count = counts.get(field)
        if type(count) is not int or count < 0:
            raise ValueError(f"{path}: {field} must be a nonnegative integer")
    hist = counts.get("return_hist")
    if (not isinstance(hist, list) or len(hist) != 9
            or any(type(count) is not int or count < 0 for count in hist)):
        raise ValueError(f"{path}: expected nine nonnegative integer histogram buckets")

    returns = sum(hist)
    if counts["zero_records"] or counts["error_records"] or counts["wait_other_errors"]:
        raise ValueError(f"{path}: unexpected EOF records or errors")
    if returns + counts["wait_eintr"] != counts["wait_calls"]:
        raise ValueError(f"{path}: wait calls do not reconcile")
    echoes = case["warmup"] + case["count"]
    items = sum(index * count for index, count in enumerate(hist))
    if counts["bytes"] != case["size"] * echoes or counts["data_records"] == 0:
        raise ValueError(f"{path}: byte total or data record count does not reconcile")
    recv_calls = counts["explicit_recv_calls"]
    if case["variant"] == "native":
        if recv_calls != 0 or items != counts["data_records"]:
            raise ValueError(f"{path}: native wait items do not reconcile with data records")
    else:
        recv_results = (counts["data_records"] + counts["explicit_recv_eintr"]
                        + counts["explicit_recv_eagain"])
        if recv_calls != items or recv_calls != recv_results:
            raise ValueError(f"{path}: readiness items and explicit receives do not reconcile")

    return {
        **case, **counts, "return_hist": json.dumps(hist), "echoes": echoes,
        "application_wait_and_recv_calls_per_echo": (counts["wait_calls"] + recv_calls) / echoes,
        "multiple_item_fraction": sum(hist[2:]) / returns,
        "mean_items": items / returns,
        "raw_server_log_sha256": digest,
    }


def publish(destination, rows):
    # The staged file is on the same filesystem. Linking publishes it atomically
    # and fails if the destination already exists, including a dangling symlink.
    with tempfile.TemporaryDirectory(dir=destination.parent) as directory:
        staged = Path(directory) / "batch-activity.csv"
        with staged.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        os.link(staged, destination)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("study", metavar="STUDY", type=Path)
    parser.add_argument("runs", metavar="RUNS_CSV", type=Path)
    parser.add_argument("output", metavar="NEW_OUTPUT_CSV", type=Path)
    args = parser.parse_args()
    try:
        cases = scheduled_cases(args.study / "study.json")
        verify_runs(args.runs, cases)
        rows = [replay_case(args.study / "runs" / ident, case) for ident, case in cases.items()]
        publish(args.output, rows)
    except (OSError, ValueError, csv.Error, ArithmeticError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()

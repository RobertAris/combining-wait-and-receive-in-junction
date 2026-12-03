"""Validate the offline evidence for the frozen Junction held primary."""

from hashlib import sha256
from itertools import zip_longest
import json
from pathlib import Path, PurePosixPath
import re


_BOOT = "02ba7db3-2e78-4005-91de-e9711f73217c"
_RATE = 4000
_PORT = 44141
_BURST_SIZE = 8
_PACING_LIMIT_NS = 10_000
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CASE_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_TSV_HEADER = b"ordinal\tcycle\tarm\tposition\tconn\toffset_ns\tkey"
_CSV_HEADER = _TSV_HEADER.replace(b"\t", b",") + (
    b",intended_ns,release_ns,write_ns,completion_ns,status"
)


def _require_fields(record, fields):
    if type(record) is not dict:
        raise ValueError("expected a JSON object")
    for key, expected in fields.items():
        value = record.get(key)
        if key not in record or type(value) is not type(expected) or value != expected:
            raise ValueError(f"invalid {key}, expected {expected!r}")


def _planned_cases(plan, stock_label, candidate_label):
    for label in (stock_label, candidate_label):
        if type(label) is not str or not _CASE_LABEL.fullmatch(label):
            raise ValueError(f"invalid configuration label {label!r}")
    if stock_label == candidate_label:
        raise ValueError("stock and candidate labels must be distinct")
    _require_fields(plan, {"stage": "held", "reference": stock_label, "output": "file"})
    name = plan.get("name")
    if type(name) is not str or not re.fullmatch(r"[a-z0-9]{1,8}", name):
        raise ValueError("invalid held plan name")
    cells = plan.get("cells")
    if type(cells) is not list or len(cells) != 20:
        raise ValueError("expected twenty ordered held cells")

    configurations = {}
    cases = []
    for block in range(1, 11):
        labels = (stock_label, candidate_label)
        trial_roles = ("alone", "co")
        order = "AB"
        if block % 2 == 0:
            labels = labels[::-1]
            trial_roles = trial_roles[::-1]
            order = "BA"
        seed = 78100 + block
        for index, label in enumerate(labels, start=2 * (block - 1)):
            cell = cells[index]
            try:
                _require_fields(cell, {
                    "block": block, "label": label, "rate": _RATE, "seed": seed,
                })
                mode = cell.get("mode")
                if type(mode) is not str or not re.fullmatch(
                    r"shared|fast10|slow(?:10|20|50|65|80|90|100|120|150)|hw(?:50|65|80|90|100|120)", mode
                ):
                    raise ValueError("invalid mode")
                be_delay = cell.get("be_delay")
                if type(be_delay) is not int or be_delay not in (1, 10):
                    raise ValueError("invalid be_delay")
                expected_label = mode if be_delay == 10 else mode + "be1"
                if label != expected_label:
                    raise ValueError("label differs from actual mode and background delay")
                config = (mode, be_delay)
                if configurations.setdefault(label, config) != config:
                    raise ValueError("configuration differs between blocks")
            except ValueError as exc:
                raise ValueError(f"held plan cell {index + 1}: {exc}") from exc

            role = "baseline" if label == stock_label else "candidate"
            for trial_role in trial_roles:
                case_id = f"jf-{name}-b{block}-{label}-{trial_role}"
                cases.append((case_id, {
                    "block": block, "role": role, "trial_role": trial_role,
                    "order": order, "seed": seed, "expected_rps": _RATE,
                }))
    return cases


def _unique_object(pairs):
    record = {}
    for key, value in pairs:
        if key in record:
            raise ValueError(f"duplicate JSON field {key!r}")
        record[key] = value
    return record


def _read_receipt(path):
    try:
        with path.open(encoding="utf-8") as source:
            receipt = json.load(source, object_pairs_hook=_unique_object)
        if type(receipt) is not dict:
            raise ValueError("expected a JSON object")
        return receipt
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path.name}: {exc}") from exc


def _single_item(record, key):
    values = record.get(key)
    if type(values) is not list or len(values) != 1 or type(values[0]) is not dict:
        raise ValueError(f"expected one {key} entry")
    return values[0]


def _digest(record, key):
    value = record.get(key)
    if type(value) is not str or not _SHA256.fullmatch(value):
        raise ValueError(f"invalid {key}")
    return value


def _positive_ns(record, key):
    value = record.get(key)
    if type(value) is not int or value <= 0:
        raise ValueError(f"invalid {key}")
    return value


def _check_receipts(case: Path, seed):
    trial = _read_receipt(case / "trial.json")
    _require_fields(trial, {
        "rate": _RATE, "seed": seed, "client_exit": 0, "role": "isolated",
        "phase": "sync", "compressor": None,
    })
    service = _single_item(trial, "services")
    _require_fields(service, {"port": _PORT, "raw": "0.csv", "schedule": "0.tsv"})

    group = _read_receipt(case / "group-result.json")
    _require_fields(group, {
        "boot": _BOOT, "reason": "completed", "started_children": 1,
        "signal": None, "error": None,
    })
    exits = group.get("exits")
    if exits != [0] or type(exits[0]) is not int:
        raise ValueError("invalid exits, expected [0]")
    origin = _positive_ns(group, "origin_ns")
    start = _positive_ns(group, "start_wall_ns")
    end = _positive_ns(group, "end_wall_ns")
    if end <= start:
        raise ValueError("group wall time ends before or at its start")

    item = _single_item(group, "items")
    _require_fields(item, {"cpu": 8, "port": _PORT})
    schedule_digest = _digest(item, "schedule_sha256")
    schedule = item.get("schedule")
    if type(schedule) is not str or "\0" in schedule or (
        PurePosixPath(schedule).name != f"{schedule_digest}.tsv"
    ):
        raise ValueError("group schedule path does not match its schedule_sha256")
    return {
        "boot": group["boot"], "origin_ns": origin, "start_wall_ns": start,
        "end_wall_ns": end, "schedule_sha256": schedule_digest,
        "client_sha256": _digest(group, "sha256"),
    }


def _check_raw(case, origin, receipt_schedule_digest):
    manifest = _read_receipt(case / "digests.json")
    expected_schedule = _digest(manifest, "0.tsv")
    expected_raw = _digest(manifest, "0.csv")
    if expected_schedule != receipt_schedule_digest:
        raise ValueError("schedule hash disagrees with the group receipt")

    schedule_hash, raw_hash = sha256(), sha256()
    rows = first_rows = paced_release = paced_write = 0
    first_release = None
    last_completion = 0
    previous_offset = -1
    burst_conn = None
    prior_write = [0, 0]
    prior_completion = [0, 0]
    # Both producers emit unquoted ASCII records. Hash them before splitting so
    # the bytes we check against the receipts are the same bytes we validate.
    with (case / "0.tsv").open("rb") as schedule, (case / "0.csv").open("rb") as raw:
        schedule_header, raw_header = schedule.readline(), raw.readline()
        schedule_hash.update(schedule_header)
        raw_hash.update(raw_header)
        if schedule_header.rstrip(b"\r\n") != _TSV_HEADER:
            raise ValueError("invalid 0.tsv header")
        if raw_header.rstrip(b"\r\n") != _CSV_HEADER:
            raise ValueError("invalid 0.csv header")

        for ordinal, (planned_line, observed_line) in enumerate(zip_longest(schedule, raw)):
            if planned_line is None or observed_line is None:
                raise ValueError(f"unequal row counts at ordinal {ordinal}")
            schedule_hash.update(planned_line)
            raw_hash.update(observed_line)
            planned = planned_line.rstrip(b"\r\n").split(b"\t")
            observed = observed_line.rstrip(b"\r\n").split(b",")
            if len(planned) != 7 or len(observed) != 12 or observed[:7] != planned:
                raise ValueError(f"raw row differs from schedule at ordinal {ordinal}")
            number, cycle, arm, position, conn, offset, key = planned
            if (
                number != str(ordinal).encode("ascii") or not cycle.isdigit() or arm != b"A"
                or conn not in (b"0", b"1") or not offset.isdigit() or not key.isdigit()
            ):
                raise ValueError(f"invalid schedule fields at ordinal {ordinal}")
            burst_position = ordinal % _BURST_SIZE + 1
            if position != str(burst_position).encode("ascii"):
                raise ValueError(f"expected burst position {burst_position} at ordinal {ordinal}")
            if burst_position == 1:
                if conn == burst_conn:
                    raise ValueError(f"connection does not alternate at ordinal {ordinal}")
                burst_conn = conn
            elif conn != burst_conn:
                raise ValueError(f"connection changes within burst at ordinal {ordinal}")
            burst = ordinal // _BURST_SIZE
            connection = int(conn)
            if int(cycle) != burst or connection != burst % 2 or not 0 <= int(key) < 64:
                raise ValueError(f"cycle, connection or key differs from frozen workload at ordinal {ordinal}")
            offset_ns = int(offset)
            expected_offset = (ordinal // _BURST_SIZE) * 2_000_000 + (burst_position - 1) * 100_000
            if offset_ns != expected_offset:
                raise ValueError(f"unexpected burst spacing at ordinal {ordinal}")
            if offset_ns < previous_offset:
                raise ValueError(f"decreasing schedule offset at ordinal {ordinal}")
            previous_offset = offset_ns

            if observed[11] != b"ok":
                raise ValueError(f"failed raw status at ordinal {ordinal}: {observed[11]!r}")
            timestamps = observed[7:11]
            if not all(value.isdigit() for value in timestamps):
                raise ValueError(f"missing or invalid timestamps at ordinal {ordinal}")
            intended, release, write, completion = map(int, timestamps)
            if intended != origin + offset_ns:
                raise ValueError(f"intended timestamp disagrees with origin at ordinal {ordinal}")
            if not 0 < release <= write <= completion or completion < intended:
                raise ValueError(f"missing or unordered timestamps at ordinal {ordinal}")

            if release < prior_write[connection] or completion < prior_completion[connection]:
                raise ValueError(f"per-connection FIFO violation at ordinal {ordinal}")
            prior_write[connection] = write
            prior_completion[connection] = completion

            rows += 1
            first_release = release if first_release is None else min(release, first_release)
            last_completion = max(completion, last_completion)
            if burst_position == 1:
                first_rows += 1
                paced_release += 0 <= release - intended <= _PACING_LIMIT_NS
                paced_write += 0 <= write - intended <= _PACING_LIMIT_NS

    if not rows:
        raise ValueError("expected nonempty raw data with first requests")
    if rows % _BURST_SIZE:
        raise ValueError("incomplete final burst")
    if schedule_hash.hexdigest() != expected_schedule:
        raise ValueError("0.tsv SHA-256 does not match its receipt")
    if raw_hash.hexdigest() != expected_raw:
        raise ValueError("0.csv SHA-256 does not match its receipt")
    return {
        "raw_sha256": expected_raw, "rows": rows, "first_rows": first_rows, "failed": 0,
        "first_release_ns": first_release, "max_completion_ns": last_completion,
        "first_release_within_10us": paced_release, "first_write_within_10us": paced_write,
        "first_release_pacing": paced_release / first_rows,
        "first_write_pacing": paced_write / first_rows,
    }


def check(plan, stock_label, candidate_label, capacity: Path) -> dict:
    """Return validated case metadata and whole-trial, first-request pacing.

    The loaded plan is supplied by the caller. Results follow realized launch
    order. ``role`` and ``order`` use paired.decision's baseline/candidate and
    AB/BA conventions, with ``trial_role`` identifying alone and co trials.
    Missing, failed or inconsistent evidence raises ValueError. Pacing is a
    fraction, with its numerator and denominator also available in each result.
    """
    result = {}
    schedules = {}
    client = None
    previous_completion = 0
    for case_id, metadata in _planned_cases(plan, stock_label, candidate_label):
        case = capacity / case_id
        try:
            receipt = _check_receipts(case, metadata["seed"])
            if client is None:
                client = receipt["client_sha256"]
            if receipt["client_sha256"] != client:
                raise ValueError("client binary hash differs across cases")
            origin = receipt["origin_ns"]
            if origin <= previous_completion:
                raise ValueError("client chronology overlaps or reverses the previous case")
            digest = receipt["schedule_sha256"]
            raw = _check_raw(case, origin, digest)
            if raw["first_release_ns"] <= previous_completion:
                raise ValueError("raw release overlaps the previous case")
            if schedules.setdefault(metadata["block"], digest) != digest:
                raise ValueError("schedule bytes differ within the paired block")
        except (OSError, ValueError) as exc:
            raise ValueError(f"{case_id}: {exc}") from exc
        previous_completion = raw["max_completion_ns"]
        result[case_id] = {**metadata, **receipt, **raw}
    return result

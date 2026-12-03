#!/usr/bin/env python3
"""Replay the frozen borrowed-receive study and report matched block contrasts."""

import argparse
import csv
from datetime import datetime
import json
from pathlib import Path, PurePosixPath
import random
import re
from statistics import median
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "benchmark"))
import run_study


SEED = 20261202125
GENERATOR = "c-poll-v1"
LIBRARY_SHA256 = "9a8e609313ecf2ec04c1f6d8e844c23ecf8231f8ba82384699c44dbd4bc05ac3"
SIZES = (64, 4096)
HOLDS = (0, 50)
BLOCKS = range(1, 6)
MODES = ("native", "borrow")
WORKLOAD = dict(registered=64, active=8, rate=1000, warmup=5000, count=10000)
ARTIFACTS = ("server/host.json", "server/server.log", "client/requests.csv", "client/summary.json")
REQUEST_FIELDS = (
    "index", "phase", "connection", "intended_ns", "send_ns", "complete_ns",
    "send_lag_ns", "latency_ns", "bytes_sent", "status", "release_ns",
)
LEASE_FIELDS = (
    "data_batches", "records", "bytes", "max_batch_payload", "max_batch_backing",
    "outstanding_at_end", "release_calls",
)
CPU_FIELDS = ("guest_cpu_ns", "runtime_cpu_ns", "iokernel_cpu_ns")
LATENCY_FIELDS = ("intended_p99_ns", "release_to_completion_p99_ns", "release_delay_p99_ns")
NS_PER_SECOND = 1_000_000_000


def require(condition, message):
    if not condition:
        raise ValueError(message)


def field(obj, key, expected):
    value = obj.get(key)
    require(type(value) is type(expected) and value == expected,
            f"{key}: expected {expected!r}, got {value!r}")


def natural(obj, key, minimum=0):
    value = obj.get(key)
    require(type(value) is int and value >= minimum, f"{key}: expected integer >= {minimum}")
    return value


def object_pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def invalid_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def parse_json(raw, expected_type=dict):
    obj = json.loads(raw, object_pairs_hook=object_pairs, parse_constant=invalid_constant)
    kind = "object" if expected_type is dict else "array"
    require(isinstance(obj, expected_type), f"expected a JSON {kind}")
    return obj


def evidence_path(root, name):
    path = root
    for part in Path(name).parts:
        path = path / part
        require(not path.is_symlink(), f"{path}: symlink in evidence path")
    require(path.is_file(), f"{path}: expected a regular evidence file")
    return path


def read_json(root, name, expected_type=dict):
    try:
        return parse_json(evidence_path(root, name).read_text(encoding="utf-8"), expected_type)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{name}: {exc}") from exc


def frozen_cases(seed):
    # Replay the Williams rows and fifth permutation from run_trials.design.
    rng = random.Random(seed)
    cases = []
    williams = ((0, 1, 3, 2), (1, 2, 0, 3), (2, 3, 1, 0), (3, 0, 2, 1))
    for size in SIZES:
        treatments = [(mode, hold) for hold in HOLDS for mode in MODES]
        rng.shuffle(treatments)
        orders = list(williams)
        rng.shuffle(orders)
        orders.append(rng.sample(range(4), 4))
        for block, order in enumerate(orders, 1):
            for sequence, treatment in enumerate(order):
                variant, hold = treatments[treatment]
                cases.append(dict(
                    id=f"b{block}-s{size}-{variant}-h{hold}", block=block, sequence=sequence,
                    size=size, variant=variant, hold_us=hold, **WORKLOAD,
                ))
    return sorted(cases, key=lambda c: (
        c["block"], (c["size"] == 4096) == (c["block"] % 2 == 1), c["sequence"],
    ))


def study_cases(study):
    for key, expected in dict(schema_version=1, purpose="performance", backend="dpdk",
                              seed=SEED, generator=GENERATOR).items():
        field(study, key, expected)
    planned = frozen_cases(SEED)
    observed = study.get("cases")
    require(isinstance(observed, list) and len(observed) == len(planned),
            "study.json: expected all 40 planned cases")
    for position, (case, expected) in enumerate(zip(observed, planned), 1):
        require(isinstance(case, dict), f"study.json: case {position} must be an object")
        try:
            for key, value in expected.items():
                field(case, key, value)
            if "generator" in case:
                field(case, "generator", GENERATOR)
        except ValueError as exc:
            raise ValueError(f"study.json: case {position} ({expected['id']}): {exc}") from exc
    # Equality to the ordered design also rules out duplicate IDs and cells.
    return observed


def argv(obj, key):
    args = obj.get(key)
    require(isinstance(args, list) and args and all(isinstance(arg, str) for arg in args),
            f"{key}: expected a nonempty list of arguments")
    return args


def read_frozen_plans(root, study):
    deployment = read_json(root, "deployment.json")
    frozen = read_json(root, "commands.json", list)
    # Both modes use the new native runtime and the same guest binary.
    routed = dict(study, cases=[dict(case, variant="native") for case in study["cases"]])
    try:
        field(deployment, "generator", GENERATOR)
        field(deployment, "client_cpu", 8)
        field(deployment, "drain_seconds", 4)
        server_root = run_study.remote_path(deployment, "server_root")
        field(deployment, "server_config", str(server_root / "directpath-qs.config"))
        plans = run_study.make_plan(routed, deployment)
    except (ValueError, run_study.StudyError) as exc:
        raise ValueError(f"deployment.json: {exc}") from exc
    require(len(frozen) == len(plans), "commands.json: expected one ordered plan per case")
    for case, (_, plan), saved in zip(study["cases"], plans, frozen):
        server = plan["server_argv"]
        server[-1] = case["variant"]
        guest_separator = len(server) - 1 - server[::-1].index("--")
        server.insert(guest_separator, f"--env=JUNCTION_HOLD_US={case['hold_us']}")
        require(same_json(saved, plan),
                f"commands.json: plan for {case['id']} differs from frozen deployment replay")
    return frozen


def same_json(left, right):
    # Python's ordinary container equality treats true as 1 and 1.0 as 1.
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def execution_timestamp(execution, key):
    value = execution.get(key)
    message = f"execution.json: {key}: expected an ISO 8601 timestamp with a UTC offset"
    require(isinstance(value, str) and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?"
        r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value,
    ), message)
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(message) from exc


def validate_execution(root, execution, plan):
    field(execution, "schema_version", 1)
    field(execution, "complete", True)
    field(execution, "errors", [])
    for role in ("server", "client"):
        field(execution, f"{role}_exit", 0)
    require(same_json(execution.get("plan"), plan), "plan differs from the frozen launch")
    # The runner fills in the remote UID and wraps the client in a local watchdog.
    server = argv(execution, "server_argv")
    require(len(server) > 3 and re.fullmatch(r"DROP_PRIV_UID=[1-9][0-9]{0,9}", server[3]),
            "missing executed server UID")
    require([*server[:3], run_study.UID_PLACEHOLDER, *server[4:]] == plan["server_argv"],
            "executed server argv differs from the plan")
    client = ["timeout", f"--kill-after={run_study.CLIENT_KILL_GRACE}s",
              f"{plan['client_timeout']}s", "env", "LC_ALL=C", *plan["client_argv"]]
    field(execution, "client_argv", client)
    artifacts = execution.get("artifacts")
    require(isinstance(artifacts, dict), "missing execution artifact inventory")
    for name in ARTIFACTS:
        fingerprint = run_study.artifact_fingerprint(evidence_path(root, name))
        require(fingerprint["bytes"] > 0 and same_json(artifacts.get(name), fingerprint),
                f"{name}: byte length or SHA-256 differs from execution receipt")
    nodes = execution.get("node_names")
    require(isinstance(nodes, dict) and all(
        isinstance(nodes.get(role), str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", nodes[role])
        for role in ("server", "client")
    ), "missing physical node identities")
    require(nodes["server"].removesuffix(".").lower() != nodes["client"].removesuffix(".").lower(),
            "server and client must be on distinct nodes")
    return nodes


def validate_host(host, plan):
    field(host, "complete", True)
    field(host, "errors", [])
    field(host, "log_complete", True)
    field(host, "returncode", 0)
    server = plan["server_argv"]
    field(host, "command", server[server.index("--") + 1:])
    network_pid = int(server[server.index("--network-pid") + 1])
    field(host, "network_pid", network_pid)
    field(host, "network_exe", server[server.index("--network-exe") + 1])
    runtime_pid = natural(host, "runtime_pid", 1)
    require(runtime_pid != network_pid, "runtime and iokernel samples must use distinct PIDs")
    ticks = natural(host, "clock_ticks_per_second", 1)
    samples = host.get("samples")
    require(isinstance(samples, dict), "missing host CPU samples")
    start, end = samples.get("start"), samples.get("end")
    require(isinstance(start, dict) and isinstance(end, dict), "missing start or end host CPU samples")
    totals = {}
    windows = []
    for name, pid in (("runtime", runtime_pid), ("iokernel", network_pid)):
        first, last = start.get(name), end.get(name)
        require(isinstance(first, dict) and isinstance(last, dict), f"missing {name} CPU samples")
        try:
            field(first, "pid", pid)
            field(last, "pid", pid)
            field(last, "starttime", natural(first, "starttime"))
            start_user, start_system = natural(first, "utime"), natural(first, "stime")
            user = natural(last, "utime", start_user) - start_user
            system = natural(last, "stime", start_system) - start_system
            start_before = natural(first, "stat_read_before_ns")
            start_after = natural(first, "stat_read_after_ns", start_before)
            end_before = natural(last, "stat_read_before_ns", start_after)
            natural(last, "stat_read_after_ns", end_before)
        except ValueError as exc:
            raise ValueError(f"{name} CPU samples: {exc}") from exc
        # The counters were read somewhere inside each recorded read interval.
        windows.append((start_after, end_before))
        # Match observe_server.delta_cpu_ns: add both deltas before integer conversion.
        total = (user + system) * NS_PER_SECOND // ticks
        key = f"{name}_cpu_ns"
        field(host, key, total)
        totals[key] = total
    overlap_start = max(start_after for start_after, _ in windows)
    overlap_end = min(end_before for _, end_before in windows)
    require(overlap_start < overlap_end,
            "runtime and iokernel CPU sampling windows lack guaranteed overlap")
    return dict(**totals, clock_ticks_per_second=ticks)


def read_server_log(path, port):
    protocol = []
    markers = ("directpath enabled", "selected queue steering mode", "0000:41:00.0")
    seen = set()
    reports = {}
    with path.open(encoding="utf-8") as log:
        for line in log:
            seen.update(marker for marker in markers if marker in line)
            stripped = line.lstrip()
            marker = stripped.strip()
            if marker.startswith("LISTENING") or marker in ("MEASURE_START", "MEASURE_END"):
                protocol.append(marker)
            if stripped.startswith("LEASE_STATS "):
                key, raw = "lease", stripped.removeprefix("LEASE_STATS ")
            elif stripped.startswith("{"):
                key, raw = "guest", stripped
            else:
                continue
            require(key not in reports, f"expected one {key} JSON record")
            reports[key] = parse_json(raw)
    require(protocol == [f"LISTENING {port}", "MEASURE_START", "MEASURE_END"],
            "invalid listening port or measurement marker sequence")
    missing = sorted(set(markers) - seen)
    require(not missing, f"missing hardware markers {missing}")
    require(set(reports) == {"guest", "lease"}, "missing guest or LEASE_STATS JSON")
    return reports["guest"], reports["lease"]


def validate_guest(guest, case):
    for key, expected in dict(mode=case["variant"], warmup_completed=case["warmup"],
                              measured_completed=case["count"], size=case["size"],
                              registered=case["registered"], errors=0).items():
        field(guest, key, expected)
    start = natural(guest, "cpu_start_ns")
    end = natural(guest, "cpu_end_ns", start)
    return dict(cpu_start_ns=start, cpu_end_ns=end, guest_cpu_ns=end - start)


def validate_lease(lease, case):
    field(lease, "mode", case["variant"])
    field(lease, "hold_us", case["hold_us"])
    if "served" in lease:
        field(lease, "served", case["count"])
    counters = {key: natural(lease, key) for key in LEASE_FIELDS}
    batches, records, payload, peak, backing, outstanding, releases = (
        counters[key] for key in LEASE_FIELDS
    )
    require(payload == (case["warmup"] + case["count"]) * case["size"],
            "LEASE_STATS bytes differ from warm-up plus measured echoed payload")
    require(0 < batches <= records <= 8 * batches, "LEASE_STATS has an invalid batch/record count")
    require(records <= payload <= records * 4096, "LEASE_STATS bytes incompatible with receive records")
    require(0 < peak <= 32768 and peak + batches - 1 <= payload <= batches * peak,
            "LEASE_STATS has an invalid maximum batch payload")
    peak_records = min(8, records - batches + 1)
    require(peak <= peak_records * 4096,
            "LEASE_STATS maximum batch payload exceeds the available records")
    # Reserve at least one byte for each record outside the peak batch.
    require(peak <= payload - records + peak_records,
            "LEASE_STATS maximum batch payload leaves too few bytes for other records")
    require(outstanding == 0, "LEASE_STATS has unretired leases")
    if case["variant"] == "borrow":
        require(releases == batches, "LEASE_STATS expected one release per borrowed data batch")
        require(backing >= peak, "LEASE_STATS backing extent smaller than payload")
    else:
        require(releases == 0 and backing == 0, "LEASE_STATS reports borrowed storage or release in copied mode")
    return counters


def validate_client(summary, case, plan):
    field(summary, "complete", True)
    field(summary, "errors", [])
    config = summary.get("config")
    require(isinstance(config, dict), "missing client config")
    client = plan["client_argv"]
    generator_dir = PurePosixPath(client[8]).parent
    settings = dict(
        generator=GENERATOR, pacing="spin", library_sha256=LIBRARY_SHA256,
        library=str(generator_dir / "libwrphase.so"), host=client[client.index("--host") + 1],
        port=plan["port"],
    )
    settings.update({key: case[key] for key in (*WORKLOAD, "size")})
    for key, expected in settings.items():
        field(config, key, expected)
    drain = config.get("drain_seconds")
    require(type(drain) in (float, int) and drain == 4, "client config drain_seconds differs from the plan")
    phases = summary.get("phases")
    require(isinstance(phases, dict) and set(phases) == {"warmup", "measure"},
            "expected warmup and measure in client summary")
    return phases


def p99(values):
    require(bool(values), "nearest-rank p99 requires at least one sample")
    rank = (99 * len(values) + 99) // 100
    return sorted(values)[rank - 1]


def read_phase(reader, header, phase, first, count, case):
    columns = {sample: [] for sample in (*LATENCY_FIELDS, "send_lag_p99_ns")}
    origin = latest = None
    previous_release = 0
    previous_io = {}
    for local in range(count):
        values = next(reader, None)
        context = f"row {first + local + 2}"
        require(values is not None, f"{context}: missing {phase} row {local}")
        require(len(values) == len(header), f"{context}: wrong CSV field count")
        row = dict(zip(header, values))
        try:
            index, connection, size, intended, released, sent, completed, latency, lag = (
                int(row[key]) for key in (
                    "index", "connection", "bytes_sent", "intended_ns", "release_ns",
                    "send_ns", "complete_ns", "latency_ns", "send_lag_ns",
                )
            )
        except ValueError as exc:
            raise ValueError(f"{context}: malformed request integer") from exc
        # The writer serializes global indices, restarting round-robin at each phase.
        require(row["phase"] == phase and index == first + local and connection == local % case["active"],
                f"{context}: invalid phase, index or connection")
        require(row["status"] == "ok" and size == case["size"], f"{context}: invalid request status or bytes")
        require(0 < intended <= released <= sent <= completed, f"{context}: timestamps are out of order")
        require(previous_release <= released, f"{context}: release_ns goes backwards within {phase}")
        previous_send, previous_completion = previous_io.get(connection, (0, 0))
        require(previous_send <= sent, f"{context}: send_ns goes backwards on connection {connection}")
        require(previous_completion <= completed,
                f"{context}: complete_ns goes backwards on connection {connection}")
        previous_release = released
        previous_io[connection] = sent, completed
        require(latency == completed - intended and lag == sent - intended,
                f"{context}: recorded latency or send lag differs from timestamps")
        if local == 0:
            origin = intended
            latest = completed
        require(intended == origin + local * NS_PER_SECOND // case["rate"],
                f"{context}: intended timestamp differs from the phase grid")
        latest = max(latest, completed)
        columns["intended_p99_ns"].append(latency)
        columns["release_to_completion_p99_ns"].append(completed - released)
        columns["release_delay_p99_ns"].append(released - intended)
        columns["send_lag_p99_ns"].append(lag)
    return origin, latest, {key: p99(values) for key, values in columns.items()}


def read_latencies(path, case, phases):
    previous_end = 0
    with path.open(encoding="utf-8", newline="") as source:
        reader = csv.reader(source, strict=True)
        header = next(reader, [])
        require(len(header) == len(REQUEST_FIELDS) and set(header) == set(REQUEST_FIELDS),
                "unexpected CSV columns")
        for phase, first, count in (("warmup", 0, case["warmup"]),
                                    ("measure", case["warmup"], case["count"])):
            origin, latest, metrics = read_phase(reader, header, phase, first, count, case)
            require(previous_end <= origin, "measurement phase begins before warm-up completes")
            summary = phases[phase]
            require(isinstance(summary, dict), f"invalid client {phase} summary")
            for key in ("requested", "sent", "validated"):
                field(summary, key, count)
            require(same_json(summary.get("status_counts"), {"ok": count}),
                    f"invalid {phase} status_counts")
            elapsed = natural(summary, "elapsed_ns", 1)
            previous_end = origin + elapsed
            require(elapsed >= latest - origin, f"{phase} elapsed_ns omits a completion")
            field(summary, "latency_p99_ns", metrics["intended_p99_ns"])
            field(summary, "send_lag_p99_ns", metrics["send_lag_p99_ns"])
        require(next(reader, None) is None, "unexpected request rows after the measure phase")
    return {key: metrics[key] for key in LATENCY_FIELDS}


def cpu_us_per_completion(cpu_ns, completions):
    return cpu_ns / (1000 * completions)


def read_trial(root, case, execution, plan):
    require(same_json(read_json(root, "case.json"), case), "case.json differs from study.json")
    nodes = validate_execution(root, execution, plan)
    try:
        host = validate_host(read_json(root, "server/host.json"), plan)
    except ValueError as exc:
        raise ValueError(f"server/host.json: {exc}") from exc
    try:
        guest, lease = read_server_log(evidence_path(root, "server/server.log"), plan["port"])
        guest_cpu = validate_guest(guest, case)
        counters = validate_lease(lease, case)
    except ValueError as exc:
        raise ValueError(f"server/server.log: {exc}") from exc
    try:
        phases = validate_client(read_json(root, "client/summary.json"), case, plan)
    except ValueError as exc:
        raise ValueError(f"client/summary.json: {exc}") from exc
    try:
        latencies = read_latencies(evidence_path(root, "client/requests.csv"), case, phases)
    except (ValueError, csv.Error) as exc:
        raise ValueError(f"client/requests.csv: {exc}") from exc
    cpu = {**guest_cpu, **host}
    normalized = {f"{key.removesuffix('_ns')}_us_per_completion":
                  cpu_us_per_completion(cpu[key], case["count"]) for key in CPU_FIELDS}
    execution_path = evidence_path(root, "execution.json")
    identity = {key: case[key] for key in ("id", "block", "sequence", "variant", "hold_us", "size", *WORKLOAD)}
    return dict(
        **identity, generator=GENERATOR, library_sha256=LIBRARY_SHA256,
        server_node=nodes["server"], client_node=nodes["client"],
        execution_sha256=run_study.artifact_fingerprint(execution_path)["sha256"],
        **cpu, **normalized, **latencies, **counters,
    )


def paired_results(trials):
    by_cell = {(t["size"], t["hold_us"], t["block"], t["variant"]): t for t in trials}
    expected = {(s, h, b, m) for s in SIZES for h in HOLDS for b in BLOCKS for m in MODES}
    require(len(trials) == len(expected) and by_cell.keys() == expected,
            "pairing requires exactly one trial for each of the 40 planned cells")
    raw_metrics = (*CPU_FIELDS, *LATENCY_FIELDS, *LEASE_FIELDS)
    normalized_metrics = tuple(
        f"{key.removesuffix('_ns')}_us_per_completion" for key in CPU_FIELDS
    )
    pairs, summaries = [], []
    for size in SIZES:
        for hold in HOLDS:
            group = []
            for block in BLOCKS:
                copied = by_cell[size, hold, block, "native"]
                borrowed = by_cell[size, hold, block, "borrow"]
                require(copied["count"] == borrowed["count"], "paired completion counts differ")
                raw = {key: borrowed[key] - copied[key] for key in raw_metrics}
                normalized = {
                    name: cpu_us_per_completion(raw[key], copied["count"])
                    for key, name in zip(CPU_FIELDS, normalized_metrics)
                }
                group.append(dict(
                    size=size, hold_us=hold, block=block, copied_id=copied["id"],
                    borrowed_id=borrowed["id"], **raw, **normalized,
                ))
            pairs.extend(group)
            for metric in (*raw_metrics, *normalized_metrics):
                values = [pair[metric] for pair in group]
                summaries.append(dict(
                    size=size, hold_us=hold, metric=metric, blocks=len(values),
                    median=median(values), minimum=min(values), maximum=max(values),
                    negative=sum(v < 0 for v in values), zero=sum(v == 0 for v in values),
                    positive=sum(v > 0 for v in values),
                ))
    return pairs, summaries


def write_csv(path, rows):
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(output, rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def write_results(output, trials, pairs, summaries, frozen_inputs):
    require(not output.is_symlink() and (not output.exists() or
            (output.is_dir() and not any(output.iterdir()))), "OUTPUT must be a new or empty directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    method = dict(
        schema_version=1,
        **frozen_inputs,
        analysis_sha256=run_study.artifact_fingerprint(Path(__file__).resolve())["sha256"],
        controller_sha256=run_study.artifact_fingerprint(Path(run_study.__file__).resolve())["sha256"],
        trials=len(trials), blocks=len(BLOCKS), generator=GENERATOR, library_sha256=LIBRARY_SHA256,
        contrast=("Borrowed minus copied within each size, hold and block. "
                  "Direction counts refer to signed differences."),
        quantiles=("Nearest rank at ceil(0.99 * measured completions) within each trial. "
                   "Summaries describe five paired differences."),
        client_latency=("The client clock records intended arrival, generator release and completion. "
                        "Release delay is generator release minus intended arrival. "
                        "Guest lease release calls are a separate process-lifetime counter."),
        guest_cpu="Guest echo-thread CPU end minus start in the measurement phase.",
        runtime_cpu=("Whole Junction process CPU from host observer samples bracketing measurement. "
                     "This overlaps guest CPU. Marker observation and guest sampling have uncertain alignment."),
        iokernel_cpu=("Separate polling iokernel process CPU from host observer samples. "
                      "Both start reads finish before either end read begins, establishing overlap "
                      "with the runtime sampling window."),
        cpu_units=("Integer CPU totals are nanoseconds. Per-completion values are microseconds divided "
                   "by measured completions. Host counts have CLK_TCK granularity."),
        memory=("Lease counters span warm-up and measurement. Maximum batch payload is the largest batch "
                "in either arm. For borrow it also describes peak retained payload. Maximum batch backing "
                "is the largest sum of observed mbuf head extents in one batch. Copied guest buffers "
                "and total driver memory pinned are unmeasured."),
        evidence=("Trial IDs locate runs/<id>. Plans are replayed from the study and deployment "
                  "and checked against the ordered commands. Controller intervals follow the "
                  "frozen order without overlap. The execution SHA-256 binds each "
                  "recorded plan and the fingerprints of the four consumed artifacts."),
    )
    with tempfile.TemporaryDirectory(prefix=".borrowed-analysis-", dir=output.parent) as staging:
        bundle = Path(staging) / "results"
        bundle.mkdir()
        write_csv(bundle / "trials.csv", trials)
        write_csv(bundle / "paired.csv", pairs)
        write_csv(bundle / "summary.csv", summaries)
        (bundle / "method.json").write_text(json.dumps(method, indent=2) + "\n", encoding="utf-8")
        bundle.replace(output)


def analyze(study_root, output):
    study = read_json(study_root, "study.json")
    cases = study_cases(study)
    plans = read_frozen_plans(study_root, study)
    trials = []
    previous_finished = None
    for case, plan in zip(cases, plans):
        case_id = case["id"]
        try:
            root = study_root / "runs" / case_id
            require(not root.parent.is_symlink() and not root.is_symlink(), "symlink in run path")
            execution = read_json(root, "execution.json")
            started = execution_timestamp(execution, "started_at")
            finished = execution_timestamp(execution, "finished_at")
            require(started < finished, "execution.json: finished_at must follow started_at")
            require(previous_finished is None or previous_finished <= started,
                    "execution.json: started_at precedes the previous trial's finished_at in the frozen order")
            trial = read_trial(root, case, execution, plan)
            if trials:
                for field_name in ("server_node", "client_node", "clock_ticks_per_second"):
                    field(trial, field_name, trials[0][field_name])
            trials.append(trial)
            previous_finished = finished
        except (OSError, ValueError, run_study.StudyError) as exc:
            raise ValueError(f"runs/{case_id}: {exc}") from exc
    pairs, summaries = paired_results(trials)
    frozen_inputs = {}
    for key in ("study", "deployment", "commands"):
        path = f"{key}.json"
        frozen_inputs[key] = dict(path=path, **run_study.artifact_fingerprint(evidence_path(study_root, path)))
    write_results(output, trials, pairs, summaries, frozen_inputs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("study", metavar="STUDY", type=Path,
                        help="directory containing study.json, deployment.json, commands.json and runs")
    parser.add_argument("output", metavar="OUTPUT", type=Path, help="new or empty output directory")
    args = parser.parse_args()
    try:
        analyze(args.study, args.output)
    except (OSError, ValueError, RecursionError, run_study.StudyError) as exc:
        parser.exit(1, f"analyze_trials: {exc}\n")


if __name__ == "__main__":
    main()

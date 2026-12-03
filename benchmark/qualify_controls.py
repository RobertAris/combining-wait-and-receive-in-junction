#!/usr/bin/env python3
"""Qualify three prespecified Linux TCP generator controls from saved evidence."""

import argparse
import csv
import heapq
import ipaddress
from itertools import islice
import json
from operator import itemgetter
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import sys
import tempfile

sys.dont_write_bytecode = True
from echo_client import MAX_OUTSTANDING_BYTES, NS_PER_SECOND, REQUEST_FIELDS
from run_peer_control import READY_TIMEOUT, ARTIFACTS, watchdog, make_plan, request_lines, require_fields, validate_receipts
from run_study import (
    CLIENT_REQUESTS, CLIENT_RESOURCE, CLIENT_SUMMARY, StudyError, artifact_fingerprint, integer, read_object, ssh_argv,
)


def canonical_json(value):
    return json.dumps(value, sort_keys=True, allow_nan=False)


def is_sha256(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def verify_commands(execution, plan, config):
    commands = execution.get("commands")
    if not isinstance(commands, list) or not all(isinstance(row, dict) for row in commands):
        raise StudyError("execution.json commands must be a list of records")
    for index, row in enumerate(commands):
        if not isinstance(row.get("name"), str) or not row["name"]:
            raise StudyError(f"execution.json command {index}: expected a nonempty string name")
    records = {row["name"]: row for row in commands}
    if len(records) != len(commands):
        raise StudyError("execution.json has duplicate command names")

    expected_names = set()
    def require_command(name, role, command, stdout=None):
        expected_names.add(name)
        if name not in records:
            raise StudyError(f"missing executed command {name}")
        expected = {
            "role": role, "returncode": 0, "error": None,
            "stdout": stdout or f"ssh-{name}.stdout.log", "stderr": f"ssh-{name}.stderr.log",
            "ssh_argv": ssh_argv(plan["endpoints"][role], command),
        }
        require_fields(records[name], expected, name)

    for role in ("server", "client"):
        directory = PurePosixPath(plan["endpoints"][role]["run_dir"])
        affinity = shlex.join(["python3", "-c", "import os; print(','.join(map(str, sorted(os.sched_getaffinity(0)))))"])
        hashes = [f"sha256sum < {shlex.quote(path)}" for path in plan["sources"][role]]
        identify = "; ".join(["set -eu", "uname -s", "uname -n", "uname -r", "id -u",
                              'printf "%s\\n" "${SSH_CONNECTION:?}"', affinity, *hashes])
        require_command(f"identify-{role}", role, identify)
        parent = shlex.join(["mkdir", "-p", "--", str(directory.parent)])
        create = shlex.join(["mkdir", "-m", "700", "--", str(directory)])
        require_command(f"prepare-{role}", role, f"umask 077 && {parent} && exec {create}")
        workload = "umask 077 && exec " + shlex.join(plan[f"{role}_argv"])
        if role == "server":
            log = str(directory / "server.log")
            workload += f" > {shlex.quote(log)} 2>&1"
            marker = f"LISTENING {config['port']}"
            grep = shlex.join(["grep", "-F", "-x", "-m", "1", "--", marker, log])
            ready = watchdog(READY_TIMEOUT, "sh", "-c", f"until {grep} 2>/dev/null; do sleep 0.25; done")
            require_command("ready", role, shlex.join(ready))
        require_command(role, role, workload)
        for filename, source in ARTIFACTS[role]:
            require_command("fetch-" + filename.replace("/", "-"), role,
                            shlex.join(["cat", "--", str(directory / source)]), filename)
    if set(records) != expected_names:
        raise StudyError("execution.json contains unexpected command records")


def endpoint_identity(observed, plan, config):
    identity = {}
    for role, cpus in (("server", config["worker_cpus"]), ("client", [config["client_cpu"]])):
        label = f"observed {role} endpoint"
        record = observed.get(role) if isinstance(observed, dict) else None
        require_fields(record, {"system": "Linux"}, label)
        node, kernel = record.get("node"), record.get("kernel")
        if not all(isinstance(value, str) and value.strip() for value in (node, kernel)):
            raise StudyError(f"{label}: missing node or kernel")
        origin_ip, local_ip = record.get("ssh_origin_ip"), record.get("ssh_local_ip")
        if not all(isinstance(address, str) for address in (origin_ip, local_ip)):
            raise StudyError(f"{label}: SSH origin and local addresses must be IP address strings")
        try:
            integer(record, "uid", 1)
            for field in ("ssh_origin_port", "ssh_local_port"):
                integer(record, field, 1, 65535)
            ipaddress.ip_address(origin_ip)
            local_ip = str(ipaddress.ip_address(local_ip))
        except (ValueError, StudyError) as exc:
            raise StudyError(f"{label}: {exc}") from exc
        allowed = record.get("allowed_cpus")
        if (not isinstance(allowed, list) or any(type(cpu) is not int or cpu < 0 for cpu in allowed)
                or not set(cpus).issubset(allowed)):
            raise StudyError(f"{label}: invalid CPU affinity for configured CPUs")
        sources = record.get("source_sha256")
        if (not isinstance(sources, dict) or not set(plan["sources"][role]).issubset(sources)
                or not all(map(is_sha256, sources.values()))):
            raise StudyError(f"{label}: missing or invalid source SHA-256 evidence")
        identity[role] = {
            "node": node.removesuffix(".").casefold(),
            "kernel": kernel,
            "ssh_local_ip": local_ip,
            "source_sha256": sources,
        }
    try:
        canonical_json(observed)
    except ValueError as exc:
        raise StudyError("observed_endpoints contains a nonfinite JSON value") from exc
    return identity


def verify_identity_output(folder, observed, plan, same_node):
    for role in ("server", "client"):
        path = folder / f"ssh-identify-{role}.stdout.log"
        # Compact historical development fixtures retain the original command receipt.
        if same_node and not path.exists():
            continue
        value = observed[role]
        expected = [value["system"], value["node"], value["kernel"], str(value["uid"]),
                    ",".join(map(str, value["allowed_cpus"]))]
        expected.extend(value["source_sha256"][source] + "  -" for source in plan["sources"][role])
        lines = path.read_text(encoding="ascii").splitlines()
        if len(lines) != len(expected) + 1:
            raise StudyError(f"identify-{role}: unexpected raw identity line count")
        conn = lines.pop(4).split()
        if (len(conn) != 4 or ipaddress.ip_address(conn[0]) != ipaddress.ip_address(value["ssh_origin_ip"])
                or conn[1] != str(value["ssh_origin_port"])
                or ipaddress.ip_address(conn[2]) != ipaddress.ip_address(value["ssh_local_ip"])
                or conn[3] != str(value["ssh_local_port"]) or lines != expected):
            raise StudyError(f"identify-{role}: observed endpoint contradicts raw identification output")


def verify_launch_outputs(folder, plan, config, same_node):
    marker = f"LISTENING {config['port']}\n".encode("ascii")
    peer_lines = (folder / "peer/server.log").read_bytes().splitlines(keepends=True)
    if peer_lines.count(marker) != 1:
        raise StudyError("peer/server.log: expected the original listening marker once")
    ready = folder / "ssh-ready.stdout.log"
    if (not same_node or ready.exists()) and ready.read_bytes() != marker:
        raise StudyError("ready: original readiness output contradicts the planned port")
    argv = plan["client_argv"]
    child = argv[argv.index("taskset"):]
    expected = 'Command being timed: "' + " ".join(child) + '"'
    with (folder / CLIENT_RESOURCE).open(encoding="utf-8") as stream:
        commands = [line.strip() for line in stream if line.lstrip().startswith("Command being timed:")]
    if commands != [expected]:
        raise StudyError("GNU time: recorded child command contradicts the planned client")


def library_identity(client_config, observed_client, client_root):
    library = client_config.get("library")
    digest = client_config.get("library_sha256")
    if not isinstance(library, str) or not library or not is_sha256(digest):
        raise StudyError("compiled client summary lacks the observed library path or SHA-256")
    if library != str(PurePosixPath(client_root) / "bench" / "libwrphase.so"):
        raise StudyError("compiled client library path contradicts the executed default")
    # The current producer records the loaded library in the hashed client
    # summary. Also check the endpoint digest if the library was inventoried.
    endpoint_digest = observed_client["source_sha256"].get(library)
    if endpoint_digest is not None and endpoint_digest != digest:
        raise StudyError("compiled client library SHA-256 differs from the endpoint evidence")
    return {"path": library, "sha256": digest}


def read_manifest(folder, name, evidence):
    path = folder / name
    evidence[name] = artifact_fingerprint(path)
    return read_object(path)


def verify_artifacts(folder, execution, evidence):
    records = execution.get("artifacts")
    if not isinstance(records, dict):
        raise StudyError("execution.json lacks artifact fingerprints")
    for paths in ARTIFACTS.values():
        for name, _ in paths:
            fingerprint = artifact_fingerprint(folder / name)
            if not fingerprint["bytes"]:
                raise StudyError(f"{name}: empty artifact")
            require_fields(records.get(name), fingerprint, f"{name} fingerprint")
            evidence[name] = fingerprint


def phase_diagnostics(client, config):
    phases = {}
    for phase, count in (("warmup", config["warmup"]), ("measure", config["count"])):
        summary = client["phases"][phase]
        try:
            elapsed = integer(summary, "elapsed_ns", int(bool(count)), None if count else 0)
            cpu = integer(summary, "thread_cpu_ns", 0, elapsed)
            outstanding = integer(summary, "max_outstanding_per_connection", int(bool(count)),
                                  min(count, MAX_OUTSTANDING_BYTES // config["size"]))
        except StudyError as exc:
            raise StudyError(f"client {phase}: {exc}") from exc
        phases[phase] = {
            "requested": summary["requested"],
            "sent": summary["sent"],
            "validated": summary["validated"],
            "elapsed_ns": elapsed,
            "thread_cpu_ns": cpu,
            "thread_cpu_fraction": cpu / elapsed if elapsed else None,
            "max_outstanding_per_connection": outstanding,
        }
    return phases


def scan_timings(path, phases):
    # Nearest rank ceil((d-1)*n/d) is the smallest member of the
    # largest floor(n/d)+1 samples. Keep only those tails.
    count = phases["measure"]["requested"]
    p99_size = count // 100 + 1
    p999_size = count // 1000 + 1
    primary, from_release, release_lag = [], [], []
    tails = ((primary, p99_size), (from_release, p99_size), (release_lag, p999_size))
    timings = itemgetter(*(REQUEST_FIELDS.index(name)
                           for name in ("intended_ns", "complete_ns", "release_ns")))
    with path.open(newline="", encoding="ascii") as stream:
        rows = csv.reader(request_lines(stream), strict=True)
        # Receipt validation has already checked the header and phase row counts.
        next(rows)
        for name in ("warmup", "measure"):
            phase = phases[name]
            first_intended = None
            latest_completion = 0
            for row in islice(rows, phase["requested"]):
                intended, complete, release = map(int, timings(row))
                if first_intended is None:
                    first_intended = intended
                latest_completion = max(latest_completion, complete)
                if name == "warmup":
                    continue
                values = (complete - intended, complete - release, release - intended)
                for value, (heap, size) in zip(values, tails):
                    if len(heap) < size:
                        heapq.heappush(heap, value)
                    elif value > heap[0]:
                        heapq.heapreplace(heap, value)
            if first_intended is not None:
                span = latest_completion - first_intended
                elapsed = phase["elapsed_ns"]
                if elapsed < span:
                    raise StudyError(f"client {name}: elapsed_ns {elapsed} is shorter than CSV span of {span} ns")
    return primary[0], from_release[0], release_lag[0]


def evaluate(trial, folder, config, phases, control_rate):
    count = config["count"]
    measure = phases["measure"]
    elapsed = measure["elapsed_ns"]
    p99, release_p99, lag = scan_timings(folder / CLIENT_REQUESTS, phases)
    shift = p99 - release_p99
    numerator = count * NS_PER_SECOND
    # Evaluate both inclusive thresholds using exact integer comparisons.
    scaled_rate = control_rate * elapsed
    rate_ok = 98 * scaled_rate <= 100 * numerator <= 102 * scaled_rate
    shift_limit_times_20 = max(2_000 * 20, p99)
    shift_ok = 20 * shift <= shift_limit_times_20
    offered_ok = config["rate"] == control_rate
    trial.update(
        phases=phases, p99_ns=p99, p99_from_release_ns=release_p99, p99_shift_ns=shift,
        release_lag_p999_ns=lag, p99_us=p99 / 1_000, p99_from_release_us=release_p99 / 1_000,
        p99_shift_us=shift / 1_000, release_lag_p999_us=lag / 1_000,
        achieved_rps=numerator / elapsed, thread_cpu_fraction=measure["thread_cpu_fraction"],
        max_outstanding_per_connection=measure["max_outstanding_per_connection"],
        origin_shift_limit_us=shift_limit_times_20 / 20_000,
        offered_rate_matches=offered_ok, rate_within_2pct=rate_ok, origin_within_bound=shift_ok,
    )
    if not offered_ok:
        trial["reasons"].append(f"offered rate {config['rate']} does not match required rate {control_rate}")
    if not rate_ok:
        trial["reasons"].append("achieved rate is outside ±2% of the required control rate")
    if not shift_ok:
        trial["reasons"].append("p99 origin shift exceeds the larger of 2 µs and 5% of primary p99")


def inspect_trial(trial, folder, seen_paths, seen_keys, control_rate):
    folder = folder.resolve()
    trial["resolved_path"] = str(folder)
    if folder in seen_paths:
        first = seen_paths[folder]
        trial["study_key"] = first["study_key"]
        raise StudyError(f"duplicate control path (first supplied as {first['path']})")
    seen_paths[folder] = trial

    evidence = trial["evidence"]
    config = read_manifest(folder, "config.json", evidence)
    key = config.get("study_key")
    if isinstance(key, str):
        trial["study_key"] = key
    plan = make_plan(config)
    if key in seen_keys:
        raise StudyError(f"duplicate study_key {key!r} (first supplied as {seen_keys[key]})")
    seen_keys[key] = trial["path"]
    trial.update(generator=config["generator"], offered_rps=config["rate"], peer_ip=config["peer_ip"])
    treatment = canonical_json({name: value for name, value in config.items()
                                if name not in ("study_key", "port")})
    expected_plan = canonical_json(plan)
    if canonical_json(read_manifest(folder, "plan.json", evidence)) != expected_plan:
        raise StudyError("stored plan.json does not match config.json")
    execution = read_manifest(folder, "execution.json", evidence)
    require_fields(execution, {
        "schema_version": 1, "study_key": key, "complete": True,
        "errors": [], "server_exit": 0, "client_exit": 0,
    }, "execution.json")
    if canonical_json(execution.get("plan")) != expected_plan:
        raise StudyError("execution.json plan does not match config.json")
    verify_commands(execution, plan, config)
    observed = execution.get("observed_endpoints")
    endpoints = endpoint_identity(observed, plan, config)
    trial["observed_endpoints"] = observed
    server, client = endpoints["server"], endpoints["client"]
    same_node = server["node"] == client["node"] or server["ssh_local_ip"] == client["ssh_local_ip"]
    if plan["purpose"] == "development" and not same_node:
        raise StudyError("same planned SSH host contradicts distinct observed endpoint identities")
    if not same_node and ipaddress.ip_address(config["peer_ip"]).is_loopback:
        raise StudyError("distinct observed nodes cannot exchange TCP through a loopback peer address")
    verify_identity_output(folder, observed, plan, same_node)
    expected_purpose = "development" if same_node else plan["purpose"]
    require_fields(execution, {"purpose": expected_purpose}, "execution.json endpoint scope")
    trial["scope"] = "development" if same_node else "physical-validation-required"
    verify_artifacts(folder, execution, evidence)
    verify_launch_outputs(folder, plan, config, same_node)
    validate_receipts(folder, config, plan["peer_timeout"])
    summary = read_object(folder / CLIENT_SUMMARY)
    library = None
    if config["generator"] == "c-poll-v1":
        library = library_identity(summary["config"], observed["client"], config["client_root"])
        trial["library"] = library
    evaluate(trial, folder, config, phase_diagnostics(summary, config), control_rate)
    return treatment, endpoints, library


def qualify(candidate_rate, folders):
    control_rate = (5 * candidate_rate + 3) // 4
    trials = []
    seen_paths, seen_keys = {}, {}
    reference = None
    for folder in folders:
        trial = {
            "path": str(folder), "study_key": None, "valid": False, "scope": None,
            "p99_us": None, "p99_from_release_us": None, "p99_shift_us": None,
            "achieved_rps": None, "release_lag_p999_us": None,
            "thread_cpu_fraction": None, "max_outstanding_per_connection": None,
            "offered_rate_matches": None, "rate_within_2pct": None, "origin_within_bound": None,
            "evidence": {}, "reasons": [],
        }
        trials.append(trial)
        try:
            identity = inspect_trial(trial, folder, seen_paths, seen_keys, control_rate)
        except (OSError, ValueError, RuntimeError, StudyError, csv.Error) as exc:
            trial["reasons"].append(str(exc))
            continue
        if reference is None:
            reference = trial["study_key"], identity
        reference_key, expected = reference
        mismatches = [
            label for actual, wanted, label in zip(
                identity, expected, ("treatment config", "observed endpoint identities", "compiled library"),
            ) if actual != wanted
        ]
        for label in mismatches:
            trial["reasons"].append(f"{label} differs from the first validated control {reference_key!r}")
        trial["valid"] = not mismatches

    scopes = {trial["scope"] for trial in trials}
    scope = next((value for value in ("development", "physical-validation-required") if value in scopes),
                 "unverified")
    return {
        "candidate_rate": candidate_rate,
        "control_rate": control_rate,
        "measurement_scope": "linux-userspace-tcp-echo",
        "scope": scope,
        "eligible": len(trials) == 3 and all(
            trial["valid"] and trial["offered_rate_matches"]
            and trial["rate_within_2pct"] and trial["origin_within_bound"] for trial in trials
        ),
        "trials": trials,
    }


def write_report(path, report):
    # Publish a complete report while refusing even a concurrent writer's path.
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".qualify-controls-",
                                     encoding="utf-8") as pending:
        json.dump(report, pending, indent=2, allow_nan=False)
        pending.write("\n")
        pending.flush()
        os.link(pending.name, path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-rate", type=int, required=True, help="candidate requests per second")
    parser.add_argument("--output", type=Path, metavar="NEW.json", required=True)
    parser.add_argument("controls", type=Path, nargs=3, metavar="CONTROL",
                        help="original run directories in prespecified order")
    args = parser.parse_args(argv)
    if args.candidate_rate <= 0:
        parser.error("--candidate-rate must be a positive integer")
    try:
        if os.path.lexists(args.output):
            raise FileExistsError(f"output already exists: {args.output}")
        write_report(args.output, qualify(args.candidate_rate, args.controls))
    except (OSError, ValueError) as exc:
        print(f"qualify_controls: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

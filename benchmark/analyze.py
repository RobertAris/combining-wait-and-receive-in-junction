#!/usr/bin/env python3
"""Validate and analyze one offline Junction echo study."""

import argparse
from array import array
from collections import Counter, defaultdict
import csv
from fractions import Fraction
import hashlib
from heapq import heappush, heapreplace, merge
from itertools import islice
import json
from operator import itemgetter
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import socket
from statistics import median
import tempfile


VARIANTS = ("direct", "wrapper", "native")
CONDITION = ("registered", "active", "size", "rate", "warmup", "count")
TREATMENT = ("generator", "pacing", "instrumentation", "library_sha256")
COMPARISON = (*CONDITION, *TREATMENT)
CLIENT_SCRIPTS = {"python": "echo_client.py", "c-poll-v1": "fast_client.py"}
PYTHON_LAUNCHER = re.compile(r"python(?:3(?:\.[0-9]+)?)?")
UID_PLACEHOLDER = "DROP_PRIV_UID=<remote UID>"
CLIENT_RESOURCE = "client-resource.txt"
CLIENT_KILL_GRACE = 5
# The runner fixes these options so SSH cannot override the planned destination.
SSH_OPTIONS = (
    "ssh", "-F", "/dev/null", "-T", "-a", "-x",
    "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no",
    "-o", "ConnectTimeout=8", "-o", "ConnectionAttempts=1",
    "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2",
)
BLOCK_KEY = ("block", "registered", "active", "size", "rate")
PHASES = ("warmup", "measure")
PRODUCER_FILES = (
    "client/requests.csv", "client/summary.json", CLIENT_RESOURCE,
    "server/server.log", "server/host.json",
)
METRICS = (
    "p99_us", "send_lag_p99_us", "achieved_rps", "guest_cpu_us_per_request",
    "runtime_cpu_us_per_request", "iokernel_cpu_us_per_request",
    "release_lag_p999_us", "p99_from_release_us", "p99_shift_us", "p99_from_send_us",
    "client_thread_cpu_fraction", "client_max_outstanding",
)
STUDY_FIELDS = ("purpose", "backend", "analysis_scope", "seed")
RUN_FIELDS = (
    "id", "block", "variant", *STUDY_FIELDS, *COMPARISON, "library", "artifact_provenance",
    "valid", "reason", "pairing_reason",
    "execution_complete", "server_exit", "client_exit", "execution_diagnostics",
    "client_complete", "client_warmup_requested", "client_warmup_sent",
    "client_warmup_validated", "client_measure_requested", "client_measure_sent",
    "client_measure_validated", "client_measure_elapsed_ns", "client_diagnostics",
    "request_status_counts", "csv_warmup_validated", "csv_measure_validated",
    "guest_warmup_completed", "guest_measured_completed", "guest_diagnostics",
    "host_complete", "host_diagnostics", *METRICS,
)
SUMMARY_FIELDS = (
    *STUDY_FIELDS, *COMPARISON, "variant", "planned_blocks", "valid_blocks", "paired_blocks",
    *(f"{metric}_{stat}" for metric in METRICS for stat in ("median", "min", "max")),
)
PAIRED_FIELDS = (
    *STUDY_FIELDS, *COMPARISON, "block", "direct_id", "variant", "variant_id",
    *(f"{metric}_delta_vs_direct" for metric in METRICS),
)
REQUEST_FIELDS = {
    "index", "phase", "connection", "intended_ns", "send_ns", "complete_ns",
    "bytes_sent", "status",
}
FAILURE_FIELDS = (
    "trial_errors", "errors", "error", "timeouts", "timeout", "timed_out",
    "timeout_count", "failures", "failed", "failed_count", "missed_sends",
)
FAILURE_STATUSES = {
    "aborted", "canceled", "cancelled", "error", "failed", "failure", "incomplete",
    "invalid", "partial", "skipped", "timed_out", "timeout",
}
MAX_U64 = (1 << 64) - 1
NS_PER_SECOND = 1_000_000_000
PYTHON_TOTAL_LIMIT = 1_000_000
COMPILED_PHASE_LIMIT = 4_000_000
COMPILED_TOTAL_LIMIT = 5_000_000
SORT_CHUNK_SIZE = 32_768
MAX_STATUS_BUCKETS = 1024
# The D11 producer brackets thread CPU with monotonic samples. Its pacing
# checks allow 2 ms for clock accounting in a nonempty phase.
CLIENT_CPU_CLOCK_SLACK_NS = 2_000_000


def integer(value, minimum=0):
    return type(value) is int and minimum <= value <= MAX_U64


def sha256_digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def reject_constant(value):
    raise ValueError(f"invalid JSON constant {value!r}")


def parse_object(text):
    value = json.loads(text, object_pairs_hook=json_object, parse_constant=reject_constant)
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def evidence_path(study, relative):
    path = study
    for part in Path(relative).parts:
        path /= part
        if path.is_symlink():
            raise ValueError(f"unexpected symbolic link: {path.relative_to(study)}")
    if not path.is_file():
        raise ValueError(f"missing or non-regular study file: {relative}")
    return path


def read_study(study):
    manifest = parse_object(evidence_path(study, "study.json").read_text(encoding="utf-8"))
    if type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 1:
        raise ValueError("study.json: expected schema_version 1")
    purpose, backend, seed = (manifest.get(key) for key in ("purpose", "backend", "seed"))
    if purpose not in ("development", "performance") or backend not in ("tap", "dpdk"):
        raise ValueError("study.json: invalid purpose or backend")
    if type(seed) is not int or not isinstance(manifest.get("cases"), list):
        raise ValueError("study.json: expected an integer seed and an ordered cases list")
    generator = manifest.get("generator", "python")
    if not isinstance(generator, str) or generator not in CLIENT_SCRIPTS:
        raise ValueError("study.json: invalid generator")
    ids = set()
    for position, case in enumerate(manifest["cases"], start=1):
        case_id = case.get("id") if isinstance(case, dict) else None
        if (not isinstance(case_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", case_id)
                or case_id in (".", "..")):
            raise ValueError(f"study.json: unsafe or missing id for case {position}: {case_id!r}")
        if case_id.casefold() in ids:
            raise ValueError(f"study.json: duplicate case id {case_id!r}")
        ids.add(case_id.casefold())
    scope = "development" if backend == "tap" else purpose
    return dict(purpose=purpose, backend=backend, analysis_scope=scope, seed=seed,
                generator=generator), manifest["cases"]


def read_guest(path):
    guest = None
    with path.open(encoding="utf-8") as file:
        for line in file:
            if line.lstrip().startswith("{"):
                if guest is not None:
                    raise ValueError("expected one guest JSON record, found multiple")
                guest = parse_object(line)
    if guest is None:
        raise ValueError("missing guest JSON record")
    return guest


def artifact_matches(path, fingerprint):
    if path.stat().st_size != fingerprint["bytes"]:
        raise ValueError("artifact byte length differs from execution.json")
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            size += len(chunk)
            digest.update(chunk)
    if size != fingerprint["bytes"] or digest.hexdigest() != fingerprint["sha256"]:
        raise ValueError("artifact byte length or SHA-256 differs from execution.json")
    return True


class RankTail:
    def __init__(self, count, numerator=99, denominator=100):
        # With all scheduled rows validated, this heap's minimum is the exact rank.
        self.capacity = count * (denominator - numerator) // denominator + 1
        self.heap = []

    def add(self, value):
        if len(self.heap) < self.capacity:
            heappush(self.heap, value)
        elif value > self.heap[0]:
            heapreplace(self.heap, value)

    @property
    def rank(self):
        return self.heap[0]


def ordered_times(samples, indices, missing):
    def recorded():
        for index in indices:
            value = samples[index]
            if value != missing:
                yield value

    previous = 0
    for value in recorded():
        if value < previous:
            break
        previous = value
    else:
        return recorded()

    # Producer rows can be shuffled, and a connection's times need not follow
    # index order. Only one chunk is boxed for sorting, even with one connection.
    times = recorded()
    chunks = []
    while chunk := list(islice(times, SORT_CHUNK_SIZE)):
        chunk.sort()
        chunks.append(array("Q", chunk))
    return merge(*chunks)


def peak_outstanding(releases, completions, active):
    if active >= len(releases):
        return int(any(completions))
    peak = 0
    for connection in range(active):
        indices = range(connection, len(releases), active)
        release_times = ordered_times(releases, indices, MAX_U64)
        complete_times = ordered_times(completions, indices, 0)
        completed = next(complete_times, None)
        pending = 0
        for released in release_times:
            # A completion at the same timestamp can precede the next release.
            while completed is not None and completed <= released:
                pending -= 1
                completed = next(complete_times, None)
            pending += 1
            if pending > peak:
                peak = pending
    return peak


def command_argv(value):
    if not isinstance(value, list) or not value or not all(isinstance(arg, str) and arg for arg in value):
        raise ValueError("expected a nonempty argv list")
    return value


def endpoint_host(endpoint):
    if not isinstance(endpoint, dict) or not isinstance(endpoint.get("ssh"), str):
        raise ValueError("expected a planned SSH endpoint with user@host and port")
    user, separator, hostname = endpoint["ssh"].partition("@")
    host = hostname.removesuffix(".").lower()
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if (not separator or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", user)
            or len(host) > 253 or not all(re.fullmatch(label, part) for part in host.split("."))):
        raise ValueError("expected a planned SSH endpoint with valid user@host")
    port = endpoint.get("port")
    if not integer(port, 1) or port > 65535:
        raise ValueError("expected a planned SSH endpoint with a valid port")
    # Match the planner's local normalization of legacy IPv4 spellings.
    try:
        return socket.inet_ntoa(socket.inet_aton(host))
    except OSError:
        return host


def check_ssh_command(commands, name, role, endpoint, remote_command):
    if not isinstance(commands, list):
        raise ValueError("missing or invalid commands list")
    records = [record for record in commands if isinstance(record, dict) and record.get("name") == name]
    if len(records) != 1 or records[0].get("role") != role:
        raise ValueError(f"expected one {name} SSH command record with role {role}")
    record = records[0]
    status = record.get("returncode")
    if type(status) is not int or status != 0 or "error" not in record or record["error"] is not None:
        raise ValueError(f"{name} SSH command must report success")
    ssh = command_argv(record.get("ssh_argv"))
    if ssh[:-1] != [*SSH_OPTIONS, "-p", str(endpoint["port"]), "--", endpoint["ssh"]]:
        raise ValueError(f"{name} SSH command options or destination differ from the planned endpoint")
    if ssh[-1] != remote_command:
        raise ValueError(f"{name} SSH command differs from the expected remote command")
    return record


def command_options(args, required, optional=()):
    options = {}
    tokens = iter(args)
    for arg in tokens:
        name, separator, value = arg.partition("=")
        if not name.startswith("--") or name[2:] not in (*required, *optional) or name[2:] in options:
            raise ValueError(f"unexpected or duplicate option {name!r}")
        if not separator:
            value = next(tokens, "")
        if not value or value.startswith("--"):
            raise ValueError(f"missing value for {name}")
        options[name[2:]] = value
    missing = set(required) - options.keys()
    if missing:
        raise ValueError(f"missing options {sorted(missing)!r}")
    return options


def check_time_report(path, child):
    # GNU time prints the child's arguments joined with spaces inside double quotes.
    expected_command = 'Command being timed: "' + " ".join(child) + '"\n'
    command_seen = exit_seen = False
    with path.open(encoding="utf-8", newline="") as report:
        for line in report:
            if exit_seen:
                raise ValueError("GNU time Exit status must be the final line")
            field = line.lstrip(" \t")
            if field.startswith("Command being timed:"):
                if command_seen or field != expected_command:
                    raise ValueError("expected one GNU time Command being timed matching the planned child")
                command_seen = True
            elif field.startswith("Exit status:"):
                if field != "Exit status: 0\n":
                    raise ValueError("GNU time Exit status must be 0")
                exit_seen = True
    if not command_seen or not exit_seen:
        raise ValueError("GNU time report is missing Command being timed or terminal Exit status")


def client_options(argv, generator):
    if argv and PurePosixPath(argv[0]).name == "taskset":
        if len(argv) < 4 or argv[1] != "-c" or not argv[2].isascii() or not argv[2].isdecimal():
            raise ValueError("invalid client taskset wrapper")
        argv = argv[3:]
    if len(argv) < 2 or not PYTHON_LAUNCHER.fullmatch(PurePosixPath(argv[0]).name):
        raise ValueError("expected a Python client launcher")
    script = PurePosixPath(argv[1])
    if script.name != CLIENT_SCRIPTS[generator]:
        raise ValueError(f"expected {CLIENT_SCRIPTS[generator]} for generator {generator}")
    optional = ("pacing", "library") if generator == "c-poll-v1" else ("pacing",)
    options = command_options(argv[2:], (*CONDITION, "host", "port", "drain-seconds", "output"), optional)
    if generator == "c-poll-v1":
        library = PurePosixPath(options.get("library", script.with_name("libwrphase.so")))
        if not library.is_absolute() or options.get("pacing", "spin") != "spin":
            raise ValueError("compiled client requires spin pacing and an absolute library path")
        options["library"] = library
    return options


def server_observer(argv):
    if (len(argv) < 8 or argv[:3] != ["sudo", "-n", "env"]
            or not re.fullmatch(r"DROP_PRIV_UID=[1-9][0-9]{0,9}", argv[3])
            or not PYTHON_LAUNCHER.fullmatch(PurePosixPath(argv[4]).name)
            or PurePosixPath(argv[5]).name != "observe_server.py"):
        raise ValueError("expected the server observer command with a positive DROP_PRIV_UID")
    split = argv.index("--")
    options = command_options(argv[6:split], ("output", "network-pid", "network-exe", "timeout"))
    return options, command_argv(argv[split + 1:])


def guest_options(argv, variant):
    launcher = PurePosixPath(argv[0])
    expected = ("native" if variant == "native" else "baseline", "build", "junction", "junction_run")
    if not launcher.is_absolute() or launcher.parts[-4:] != expected:
        raise ValueError(f"expected the {expected[0]} Junction tree for {variant}")
    split = argv.index("--")
    if split < 2 or len(argv) <= split + 1:
        raise ValueError("missing runtime configuration or guest command")
    tree = launcher.parents[2]
    if split > 2:
        loader = command_options(argv[2:split], ("interpreter_path", "glibc_path"))
        if (PurePosixPath(loader["interpreter_path"]) != tree / "install/bin/ld.so"
                or PurePosixPath(loader["glibc_path"]) != tree / "install/lib"):
            raise ValueError("loader paths differ from the selected Junction tree")
    if PurePosixPath(argv[split + 1]) != tree.parent / "bench/echo-server":
        raise ValueError("expected the echo guest for the selected Junction tree")
    return command_options(argv[split + 2:], ("mode", "bind", "port", "registered", "size", "warmup", "count"))


class Trial:
    def __init__(self, study, metadata, case):
        self.study = study
        self.case = case
        self.row = {**metadata, **{key: case.get(key) for key in ("id", "block", "variant", *CONDITION)}}
        self.row.update(generator=metadata.get("generator", "python"), artifact_provenance="missing")
        self.problems = []
        self.reported_status_counts = {}
        self.declared_pacing = False
        self.has_phase_pacing = False
        self.client_command = None
        self.server_command = None
        self.observer_settings = {}

    def require(self, condition, message):
        if not condition:
            self.problems.append(message)

    def inspect(self, relative, reader):
        try:
            path = evidence_path(self.study, Path("runs") / self.case["id"] / relative)
            return reader(path)
        except (OSError, ValueError, csv.Error, RecursionError) as error:
            self.problems.append(f"{relative}: {error}")
            return None

    def read_json(self, relative):
        return self.inspect(relative, lambda path: parse_object(path.read_text(encoding="utf-8")))

    def require_match(self, source, values, fields):
        for key in fields:
            value = values.get(key)
            self.require(integer(value) and value == self.case.get(key),
                         f"{source}: {key} differs from the scheduled case")

    def diagnostics(self, source, values, *, checked=()):
        details = {}
        for field in (*FAILURE_FIELDS, "status"):
            if field not in values:
                continue
            value = values[field]
            details[field] = value
            if field in checked:
                continue
            if field == "status":
                if isinstance(value, str):
                    status = value.strip().lower().replace("-", "_").replace(" ", "_")
                    self.require(status not in FAILURE_STATUSES, f"{source}: status reports {value!r}")
                continue
            clear = value is None or value is False or value == "" or value == [] or value == {}
            self.require(clear or (integer(value) and value == 0), f"{source}: {field} reports a failure")
        return details

    def check_case(self):
        case = self.case
        self.require(case.get("variant") in VARIANTS, "study.json: invalid variant")
        for key in ("purpose", "backend"):
            self.require(case.get(key, self.row[key]) == self.row[key],
                         f"study.json: case {key} differs from the study")
        generator = self.row["generator"]
        self.require(isinstance(generator, str) and generator in CLIENT_SCRIPTS,
                     "study.json: invalid generator")
        self.require(case.get("generator", generator) == generator,
                     "study.json: case generator differs from the study")
        for key in ("block", *CONDITION):
            self.require(integer(case.get(key), 0 if key == "warmup" else 1),
                         f"study.json: invalid {key}")
        if self.problems:
            return False
        self.require(case["active"] <= case["registered"], "study.json: active exceeds registered")
        self.require(case["size"] in (64, 4096), "study.json: unsupported payload size")
        self.require(case["warmup"] + case["count"] <= MAX_U64 + 1,
                     "study.json: request index exceeds the wire format")
        return not self.problems

    def check_request_limits(self):
        warmup, count = self.case["warmup"], self.case["count"]
        if self.row["generator"] == "c-poll-v1":
            self.require(max(warmup, count) <= COMPILED_PHASE_LIMIT,
                         f"study.json: compiled phase exceeds {COMPILED_PHASE_LIMIT:,} requests")
            limit = COMPILED_TOTAL_LIMIT
        else:
            limit = PYTHON_TOTAL_LIMIT
        self.require(warmup + count <= limit,
                     f"study.json: combined request count exceeds {limit:,} for {self.row['generator']}")
        return not self.problems

    def check_artifacts(self, artifacts):
        self.row["artifact_provenance"] = "failed"
        if not isinstance(artifacts, dict):
            self.problems.append("execution.json: missing or invalid artifacts map")
            return
        verified = True
        for name in PRODUCER_FILES:
            item = artifacts.get(name)
            if (not isinstance(item, dict) or not integer(item.get("bytes"), 1)
                    or not sha256_digest(item.get("sha256"))):
                self.problems.append(f"execution.json: missing or invalid fingerprint for {name}")
                verified = False
                continue
            if not self.inspect(name, lambda path: artifact_matches(path, item)):
                verified = False
        if verified:
            self.row["artifact_provenance"] = "verified"

    def check_identity_witness(self, commands, name, role, endpoint, command, expected):
        record = check_ssh_command(commands, name, role, endpoint, command)
        filename = f"ssh-{name}.stdout.log"
        self.require(record.get("stdout") == filename, f"{name} identity stdout path differs from runner")
        def read_identity(path):
            with path.open(encoding="ascii") as stream:
                return stream.read(512)
        observed = self.inspect(filename, read_identity)
        self.require(observed == expected + "\n", f"{name} identity stdout differs from execution.json")

    def check_commands(self, execution):
        plan = execution.get("plan")
        if not isinstance(plan, dict):
            raise ValueError("missing or invalid plan")
        self.require(plan.get("id") == self.case["id"], "execution.json: plan.id differs from the scheduled case")
        study = plan.get("study")
        generator = self.row["generator"]
        if not isinstance(study, dict):
            raise ValueError("missing or invalid plan.study")
        self.require(type(study.get("schema_version")) is int and study["schema_version"] == 1,
                     "execution.json: invalid plan.study.schema_version")
        for key in ("purpose", "backend", "seed"):
            self.require(type(study.get(key)) is type(self.row[key]) and study[key] == self.row[key],
                         f"execution.json: plan.study.{key} differs from the study")
        self.require(study.get("generator", "python") == generator,
                     "execution.json: plan.study.generator differs from the study")

        actual_client = command_argv(execution.get("client_argv"))
        actual_server = command_argv(execution.get("server_argv"))
        endpoints = plan.get("endpoints")
        if not isinstance(endpoints, dict):
            raise ValueError("missing or invalid plan.endpoints")
        commands = execution.get("commands")
        hosts = []
        for role, actual in (("client", actual_client), ("server", actual_server)):
            endpoint = endpoints.get(role)
            hosts.append(endpoint_host(endpoint))
            check_ssh_command(commands, role, role, endpoint, "exec " + shlex.join(actual))
            exit_code = execution.get(f"{role}_exit")
            self.require(type(exit_code) is int and exit_code == 0,
                         f"execution.json: {role}_exit must match the successful SSH launch")
        if self.row["purpose"] == "performance" and self.row["backend"] == "dpdk":
            self.require(hosts[0] != hosts[1],
                         "execution.json: performance requires distinct planned SSH hosts")
            nodes = execution.get("node_names")
            if not isinstance(nodes, dict):
                raise ValueError("performance requires recorded server and client OS node names")
            names = [nodes.get(role) for role in ("client", "server")]
            if not all(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name)
                       for name in names):
                raise ValueError("performance requires valid server and client OS node names")
            self.require(len({name.removesuffix(".").lower() for name in names}) == 2,
                         "execution.json: performance requires distinct recorded OS node names")
            for role in ("server", "client"):
                self.check_identity_witness(commands, f"node-name-{role}", role, endpoints[role],
                                            "uname -n", execution["node_names"][role])

        planned_client = command_argv(plan.get("client_argv"))
        client_timeout = plan.get("client_timeout")
        if not integer(client_timeout, 1):
            raise ValueError("plan.client_timeout must be a positive integer")
        wrapper = ["timeout", f"--kill-after={CLIENT_KILL_GRACE}s", f"{client_timeout}s", "env", "LC_ALL=C"]
        if actual_client != [*wrapper, *planned_client]:
            raise ValueError("client launch differs from the planned command and timeout wrapper")
        run_dir = endpoints["client"].get("run_dir")
        if not isinstance(run_dir, str) or not PurePosixPath(run_dir).is_absolute():
            raise ValueError("plan.endpoints.client.run_dir must be an absolute path")
        time_prefix = ["/usr/bin/time", "-v", "-o", f"{run_dir}/{CLIENT_RESOURCE}"]
        if len(planned_client) <= len(time_prefix) or planned_client[:len(time_prefix)] != time_prefix:
            raise ValueError(f"planned GNU time command must write {CLIENT_RESOURCE} in the client run directory")
        timed_child = planned_client[len(time_prefix):]
        self.inspect(CLIENT_RESOURCE, lambda path: check_time_report(path, timed_child))
        self.client_command = client_options(timed_child, generator)
        self.require(self.client_command["output"] == f"{run_dir}/client",
                     "execution.json: client output differs from its retrieved artifact directory")

        planned_server = command_argv(plan.get("server_argv"))
        observer, self.server_command = server_observer(actual_server)
        server_run_dir = endpoints["server"].get("run_dir")
        self.require(isinstance(server_run_dir, str) and PurePosixPath(server_run_dir).is_absolute()
                     and observer["output"] == f"{server_run_dir}/server",
                     "execution.json: observer output differs from its retrieved artifact directory")
        self.check_identity_witness(commands, "server-uid", "server", endpoints["server"],
                                    "id -u", actual_server[3].removeprefix("DROP_PRIV_UID="))
        self.require(planned_server == [*actual_server[:3], UID_PLACEHOLDER, *actual_server[4:]],
                     "execution.json: actual server observer command differs from the plan")
        network_pid, timeout = int(observer["network-pid"]), int(observer["timeout"])
        self.require(integer(network_pid, 1), "execution.json: invalid observer network PID")
        self.require(integer(plan.get("server_timeout"), 1) and plan["server_timeout"] == timeout,
                     "execution.json: observer timeout differs from plan.server_timeout")
        self.observer_settings = dict(network_pid=network_pid, network_exe=observer["network-exe"],
                                      timeout_seconds=timeout)
        guest = guest_options(self.server_command, self.case["variant"])
        self.require(guest["mode"] == self.case["variant"],
                     "execution.json: guest mode differs from the scheduled variant")
        client_counts = tuple(key for key in CONDITION if key != "rate")
        self.require_match("execution.json client",
                           {key: int(self.client_command[key]) for key in client_counts}, client_counts)
        parse_rate = int if generator == "c-poll-v1" else float
        rate = parse_rate(self.client_command["rate"])
        self.require(rate == self.case["rate"], "execution.json: client rate differs from the scheduled case")
        self.require_match("execution.json guest", {key: int(guest[key])
                           for key in ("registered", "size", "warmup", "count")},
                           ("registered", "size", "warmup", "count"))
        port = plan.get("port")
        self.require(integer(port, 1) and port <= 65535 and port == int(guest["port"])
                     and port == int(self.client_command["port"]),
                     "execution.json: client and guest ports must match plan.port")
        self.require(guest["bind"] == self.client_command["host"],
                     "execution.json: client host differs from the guest bind address")

    def check_execution(self, execution, layout_valid):
        source = "execution.json"
        for role in ("server", "client"):
            key = f"{role}_exit"
            statuses = [execution[name] for name in (key, f"{role}_returncode") if name in execution]
            self.row[key] = statuses[0] if statuses else None
            self.require(bool(statuses) and all(type(code) is int and code == 0 for code in statuses),
                         f"{source}: {key} must be zero in each reported field")
        self.row["execution_complete"] = execution.get("complete")
        self.row["execution_diagnostics"] = json.dumps(
            self.diagnostics(source, execution, checked=("trial_errors",))
        )
        self.require(execution.get("complete") is True, f"{source}: complete must be true")
        self.require(execution.get("trial_errors", []) == [], f"{source}: expected an empty trial_errors list")
        if ("artifacts" not in execution and self.row["generator"] == "python"
                and not any(key in execution for key in ("schema_version", "plan", "client_argv",
                                                         "server_argv", "commands"))):
            self.row["artifact_provenance"] = "historical-unfingerprinted"
            return
        self.check_artifacts(execution.get("artifacts"))
        if layout_valid:
            try:
                self.check_commands(execution)
            except (ValueError, ZeroDivisionError) as error:
                self.problems.append(f"{source}: {error}")

    def check_status_counts(self, source, report, details, phase=None):
        if "status_counts" not in report:
            return
        counts = report["status_counts"]
        details["status_counts"] = counts
        if not isinstance(counts, dict) or not all(integer(n) for n in counts.values()):
            self.problems.append(f"{source}: invalid status_counts")
            return
        positive = {status: count for status, count in counts.items() if count}
        failed = sorted(positive.keys() - {"ok"})
        if failed:
            self.problems.append(f"{source}: status_counts reports failure statuses {failed!r}")
        if phase is None or phase in PHASES:
            self.reported_status_counts[phase] = positive

    def check_client_treatment(self, source, config, details):
        generator = self.row["generator"]
        self.require(config.get("generator", "python") == generator,
                     f"{source}: config.generator differs from the study")
        if generator == "c-poll-v1":
            self.require(config.get("pacing") == "spin", f"{source}: compiled generator requires spin pacing")
            library, digest = config.get("library"), config.get("library_sha256")
            details.update(library=library, library_sha256=digest)
            valid_path = isinstance(library, str) and PurePosixPath(library).is_absolute()
            self.require(valid_path, f"{source}: expected an absolute config.library path")
            if valid_path:
                self.row["library"] = library
            self.require(sha256_digest(digest), f"{source}: missing or invalid config.library_sha256")
            if sha256_digest(digest):
                self.row["library_sha256"] = digest
            if valid_path and self.client_command is not None:
                self.require(PurePosixPath(library) == self.client_command["library"],
                             f"{source}: config.library differs from the client command")
        else:
            self.require("library" not in config and "library_sha256" not in config,
                         f"{source}: unexpected compiled library identity for the Python generator")

        if self.client_command is not None:
            options = self.client_command
            try:
                expected_drain = float(options["drain-seconds"])
                drain = config.get("drain_seconds")
                self.require(type(drain) in (float, int) and drain == expected_drain
                             and 0 < expected_drain <= (1 << 31) - 1,
                             f"{source}: config.drain_seconds differs from the client command")
                self.require(integer(config.get("port"), 1) and config["port"] == int(options["port"]),
                             f"{source}: config.port differs from the client command")
            except ValueError as error:
                self.problems.append(f"execution.json: invalid client options: {error}")
            self.require(config.get("host") == options["host"],
                         f"{source}: config.host differs from the client command")
            if "pacing" in options or "pacing" in config:
                self.require(config.get("pacing") == options.get("pacing", "spin"),
                             f"{source}: config.pacing differs from the client command")

    def check_client(self, client):
        source = "client/summary.json"
        self.row["client_complete"] = client.get("complete")
        self.require(client.get("complete") is True, f"{source}: complete must be true")
        self.require(client.get("errors") == [], f"{source}: expected an empty errors list")
        details = self.diagnostics(source, client, checked=("errors",))
        self.check_status_counts(source, client, details)
        config = client.get("config")
        self.require(isinstance(config, dict), f"{source}: missing or invalid config")
        if isinstance(config, dict):
            self.check_client_treatment(source, config, details)
            self.require_match(source, config, (key for key in CONDITION if key != "rate"))
            rate = config.get("rate")
            self.require(type(rate) in (int, float) and rate == self.case.get("rate"),
                         f"{source}: rate differs from the scheduled case")
            self.declared_pacing = "pacing" in config
            if self.declared_pacing:
                pacing = config["pacing"]
                if pacing in ("selector", "spin"):
                    self.row["pacing"] = pacing
                else:
                    details["pacing"] = pacing
                    self.problems.append(f"{source}: invalid config pacing")
        phases = client.get("phases")
        if not isinstance(phases, dict):
            self.problems.append(f"{source}: missing or invalid phases")
            phases = {}
        for phase in PHASES:
            self.require(phase in phases, f"{source}: {phase}: missing phase summary")

        origins = {}
        elapsed = {}
        phase_pacing = {}
        pacing_fields = ("thread_cpu_ns", "max_outstanding_per_connection")
        for phase, phase_data in phases.items():
            label = f"{source}: {phase}"
            if not isinstance(phase_data, dict):
                self.problems.append(f"{label}: invalid phase summary")
                continue
            phase_details = self.diagnostics(label, phase_data)
            if phase in (*PHASES, "teardown"):
                details[phase] = phase_details
            else:
                details.setdefault("other_phases", {})[phase] = phase_details
            self.check_status_counts(label, phase_data, phase_details, phase)
            if "complete" in phase_data:
                phase_details["complete"] = phase_data["complete"]
                self.require(phase_data["complete"] is True, f"{label}: complete must be true")
            if phase == "teardown" and "status" in phase_data:
                self.require(phase_data["status"] == "ok", f"{label}: status must be ok")

            if phase not in PHASES:
                continue
            count_field = "count" if phase == "measure" else "warmup"
            for field in ("requested", "sent", "validated"):
                value = phase_data.get(field)
                self.row[f"client_{phase}_{field}"] = value
                self.require(integer(value) and value == self.case.get(count_field),
                             f"{label}: {field} differs from the scheduled count")
            if "start_ns" in phase_data:
                start = phase_data["start_ns"]
                self.require(integer(start), f"{label}: invalid start_ns")
                if integer(start):
                    origins[phase] = start
            if phase == "measure" or self.declared_pacing:
                elapsed[phase] = phase_data.get("elapsed_ns")
                minimum = 0 if phase == "warmup" and self.case.get("warmup") == 0 else 1
                self.require(integer(elapsed[phase], minimum), f"{label}: invalid elapsed_ns")
            if phase == "measure":
                self.row["client_measure_elapsed_ns"] = elapsed[phase]
            reported_pacing = {key: phase_data[key] for key in pacing_fields if key in phase_data}
            phase_details.update(reported_pacing)
            self.has_phase_pacing = self.has_phase_pacing or bool(reported_pacing)
            if self.declared_pacing:
                thread_cpu, outstanding = (reported_pacing.get(key) for key in pacing_fields)
                for key, value in zip(pacing_fields, (thread_cpu, outstanding)):
                    self.require(integer(value), f"{label}: invalid {key}")
                scheduled = self.case.get(count_field)
                active = self.case.get("active")
                if integer(scheduled) and integer(active, 1) and integer(outstanding):
                    minimum = 1 if scheduled else 0
                    limit = (scheduled + active - 1) // active
                    self.require(minimum <= outstanding <= limit,
                                 f"{label}: max_outstanding_per_connection {outstanding} "
                                 f"is outside the scheduled phase's round-robin range [{minimum}, {limit}]")
                if integer(scheduled) and integer(thread_cpu) and integer(elapsed[phase]):
                    cpu_limit = elapsed[phase] + CLIENT_CPU_CLOCK_SLACK_NS if scheduled else 0
                    self.require(thread_cpu <= cpu_limit,
                                 f"{label}: thread_cpu_ns {thread_cpu} exceeds the phase CPU "
                                 f"limit of {cpu_limit} ns (elapsed_ns {elapsed[phase]})")
                phase_pacing[phase] = thread_cpu, outstanding
        self.row["client_diagnostics"] = json.dumps(details)
        return elapsed, origins, phase_pacing

    def check_guest(self, guest):
        source = "server/server.log"
        for phase in ("warmup", "measured"):
            self.row[f"guest_{phase}_completed"] = guest.get(f"{phase}_completed")
        self.row["guest_diagnostics"] = json.dumps(self.diagnostics(source, guest, checked=("errors",)))
        self.require(guest.get("mode") == self.case.get("variant"), f"{source}: mode mismatch")
        self.require_match(source, guest, ("registered", "size"))
        self.require_match(source, guest, (key for key in CONDITION if key in guest
                                           and key not in ("registered", "size")))
        for key, case_key in (("warmup_completed", "warmup"), ("measured_completed", "count")):
            self.require(integer(guest.get(key)) and guest[key] == self.case.get(case_key),
                         f"{source}: {key} differs from the scheduled count")
        errors = guest.get("errors")
        self.require(integer(errors) and errors == 0, f"{source}: guest errors must be zero")
        start, end = guest.get("cpu_start_ns"), guest.get("cpu_end_ns")
        if integer(start) and integer(end) and start <= end:
            return end - start
        self.problems.append(f"{source}: invalid guest CPU sample boundaries")
        return None

    def check_host(self, host):
        source = "server/host.json"
        self.row["host_complete"] = host.get("complete")
        self.row["host_diagnostics"] = json.dumps(self.diagnostics(source, host))
        self.require(host.get("complete") is True, f"{source}: complete must be true")
        if self.server_command is not None:
            self.require(host.get("command") == self.server_command,
                         f"{source}: observed command differs from the executed Junction and guest command")
        for key, expected in self.observer_settings.items():
            if key in host:
                value = host[key]
                types = (int, float) if key == "timeout_seconds" else (type(expected),)
                self.require(type(value) in types and value == expected,
                             f"{source}: {key} differs from the observer command")
        counters = host.get("runtime_cpu_ns"), host.get("iokernel_cpu_ns")
        self.require(all(integer(value) for value in counters), f"{source}: invalid host CPU counters")
        return counters

    def check_requests(self, path, layout_valid, origins, elapsed, phase_pacing):
        case = self.case
        statuses = defaultdict(Counter)
        status_buckets = omitted_statuses = 0
        phase_sizes = dict(zip(PHASES, (case["warmup"], case["count"]))) if layout_valid else {}
        seen = {}
        validated = dict.fromkeys(PHASES, 0)
        first_error = None
        last_warmup_completion = None
        minimum_elapsed = dict.fromkeys(PHASES, 0)
        outstanding = {}
        tails = ()
        try:
            with path.open(encoding="utf-8", newline="") as file:
                reader = csv.reader(file, strict=True)
                header = next(reader, [])
                if not REQUEST_FIELDS.issubset(header) or len(header) != len(set(header)):
                    raise ValueError("missing or duplicate CSV columns")
                phase_column, status_column = header.index("phase"), header.index("status")
                numeric_fields = ("index", "connection", "intended_ns", "send_ns", "complete_ns", "bytes_sent")
                numbers = itemgetter(*(header.index(key) for key in numeric_fields))
                has_release = "release_ns" in header
                if has_release:
                    self.row["instrumentation"] = "release_ns"
                    release_column = header.index("release_ns")
                if has_release or self.declared_pacing or self.has_phase_pacing:
                    self.require(has_release and self.declared_pacing,
                                 "D11 instrumentation requires both client/summary.json config.pacing "
                                 "and client/requests.csv release_ns")
                else:
                    # D10 used selector pacing without D11 instrumentation.
                    self.row.update(pacing="selector", instrumentation="legacy")
                if layout_valid:
                    seen = {phase: bytearray(count) for phase, count in phase_sizes.items()}
                    latency, send_lag = RankTail(case["count"]), RankTail(case["count"])
                    tails = (latency, send_lag)
                    if has_release:
                        release_lag = RankTail(case["count"], 999, 1000)
                        release_latency, send_latency = RankTail(case["count"]), RankTail(case["count"])
                        tails += (release_lag, release_latency, send_latency)
                        for phase, (_, depth) in phase_pacing.items():
                            if integer(depth):
                                count = phase_sizes[phase]
                                outstanding[phase] = array("Q", [MAX_U64]) * count, array("Q", [0]) * count
                for request in reader:
                    if not request:
                        continue
                    phase = request[phase_column] if phase_column < len(request) else ""
                    status = request[status_column] if status_column < len(request) else ""
                    phase_label, status_label = phase or "<missing>", status or "<missing>"
                    counters = statuses.get(phase_label)
                    if counters is not None and status_label in counters:
                        counters[status_label] += 1
                    elif status_buckets < MAX_STATUS_BUCKETS:
                        statuses[phase_label][status_label] = 1
                        status_buckets += 1
                    else:
                        omitted_statuses += 1
                    if not layout_valid:
                        continue
                    try:
                        if len(request) != len(header) or phase not in PHASES:
                            raise ValueError("wrong field count or unknown phase")
                        index, connection, intended, sent, completed, size = map(int, numbers(request))
                        measuring = phase == "measure"
                        local = index - case["warmup"] if measuring else index
                        phase_seen = seen[phase]
                        if not 0 <= local < len(phase_seen) or phase_seen[local]:
                            raise ValueError("out-of-phase or duplicate index")
                        if status != "ok" or size != case["size"]:
                            raise ValueError("request status or bytes_sent is invalid")
                        if connection != local % case["active"]:
                            raise ValueError("connection differs from the phase round-robin assignment")
                        if not integer(completed) or not 0 <= intended <= sent <= completed:
                            raise ValueError("invalid intended, send or completion timestamps")
                        if has_release:
                            released = int(request[release_column])
                            if not intended <= released <= sent:
                                raise ValueError("release_ns is outside the intended-to-send interval")
                        origin = intended - local * NS_PER_SECOND // case["rate"]
                        if origin < 0 or origin != origins.setdefault(phase, origin):
                            raise ValueError("intended timestamp differs from the phase arrival grid")
                    except ValueError as error:
                        if first_error is None:
                            first_error = f"client/requests.csv:{reader.line_num}: {error}"
                        continue
                    phase_seen[local] = 1
                    validated[phase] += 1
                    elapsed_at_completion = completed - origin
                    if elapsed_at_completion > minimum_elapsed[phase]:
                        minimum_elapsed[phase] = elapsed_at_completion
                    # Equal endpoints give no evidence of a positive interval.
                    if has_release and released < completed and phase in outstanding:
                        releases, completions = outstanding[phase]
                        releases[local], completions[local] = released, completed
                    if measuring:
                        latency.add(completed - intended)
                        send_lag.add(sent - intended)
                        if has_release:
                            release_lag.add(released - intended)
                            release_latency.add(completed - released)
                            send_latency.add(completed - sent)
                    elif last_warmup_completion is None or completed > last_warmup_completion:
                        last_warmup_completion = completed
        finally:
            self.row["request_status_counts"] = json.dumps(statuses)
            self.require(not omitted_statuses,
                         f"client/requests.csv: too many distinct phase/status pairs ({omitted_statuses} rows omitted from counts)")
            for phase, expected in self.reported_status_counts.items():
                if phase is None:
                    observed = sum((statuses.get(key, Counter()) for key in PHASES), Counter())
                    scope = "all traffic"
                else:
                    observed = statuses.get(phase, {})
                    scope = phase
                self.require(dict(observed) == expected,
                             f"client/requests.csv: {scope} statuses differ from client summary")
            if layout_valid:
                for phase in PHASES:
                    self.row[f"csv_{phase}_validated"] = validated[phase]
                if first_error:
                    self.problems.append(first_error)
        for phase, count in phase_sizes.items():
            self.require(validated[phase] == count,
                         f"client/requests.csv: {validated[phase]}/{count} validated {phase} rows")
        if last_warmup_completion is not None and "measure" in origins:
            self.require(last_warmup_completion <= origins["measure"],
                         "client/requests.csv: measurement grid starts before warm-up finishes")
        for phase, duration in elapsed.items():
            minimum = minimum_elapsed[phase]
            if integer(duration):
                self.require(duration >= minimum,
                             f"client/summary.json: {phase} elapsed_ns {duration} is shorter than "
                             f"the latest validated completion ({minimum} ns after phase start)")
        for phase, (releases, completions) in outstanding.items():
            lower_bound = peak_outstanding(releases, completions, case["active"])
            _, reported = phase_pacing[phase]
            self.require(reported >= lower_bound,
                         f"client/summary.json: {phase} max_outstanding_per_connection {reported} "
                         f"is below the lower bound of {lower_bound} from client/requests.csv timestamps")
        return tails

    def analyze(self):
        layout_valid = self.check_case()
        if layout_valid and not self.check_request_limits():
            self.row.update(valid=False, reason="; ".join(self.problems))
            return self.row
        copied = self.read_json("case.json")
        if copied is not None:
            self.require(json.dumps(copied, sort_keys=True) == json.dumps(self.case, sort_keys=True),
                         "case.json: differs from the exact scheduled case")
        execution = self.read_json("execution.json")
        if execution is not None:
            self.check_execution(execution, layout_valid)
        client = self.read_json("client/summary.json")
        elapsed, origins, phase_pacing = self.check_client(client) if client is not None else ({}, {}, {})
        samples = self.inspect("client/requests.csv",
                               lambda path: self.check_requests(path, layout_valid, origins, elapsed, phase_pacing))
        guest = self.inspect("server/server.log", read_guest)
        guest_cpu = self.check_guest(guest) if guest is not None else None
        host = self.read_json("server/host.json")
        host_cpu = self.check_host(host) if host is not None else None
        self.row.update(valid=not self.problems, reason="; ".join(self.problems))
        if not self.problems:
            latency, send_lag, *release_samples = samples
            count = self.case["count"]
            runtime_cpu, iokernel_cpu = host_cpu
            intended_p99 = latency.rank
            self.row.update(
                p99_us=intended_p99 / 1000,
                send_lag_p99_us=send_lag.rank / 1000,
                achieved_rps=count * NS_PER_SECOND / elapsed["measure"],
                guest_cpu_us_per_request=guest_cpu / (1000 * count),
                runtime_cpu_us_per_request=runtime_cpu / (1000 * count),
                iokernel_cpu_us_per_request=iokernel_cpu / (1000 * count),
            )
            if self.declared_pacing:
                release_lag, release_latency, send_latency = release_samples
                release_p99 = release_latency.rank
                thread_cpu, outstanding = phase_pacing["measure"]
                self.row.update(
                    release_lag_p999_us=release_lag.rank / 1000,
                    p99_from_release_us=release_p99 / 1000,
                    p99_shift_us=(intended_p99 - release_p99) / 1000,
                    p99_from_send_us=send_latency.rank / 1000,
                    client_thread_cpu_fraction=thread_cpu / elapsed["measure"],
                    client_max_outstanding=outstanding,
                )
        return self.row


def paired_results(runs, metadata):
    # The layout identifies blocks before warm-up and measured counts are compared.
    blocks = defaultdict(list)
    for row in runs:
        row["pairing_reason"] = ""
        if all(integer(row[key], 1) for key in BLOCK_KEY):
            blocks[tuple(row[key] for key in BLOCK_KEY)].append(row)
        else:
            row["pairing_reason"] = "invalid scheduled block or condition"

    pairs = []
    grouped = defaultdict(list)
    for rows in blocks.values():
        problems = []
        variants = [row["variant"] for row in rows]
        if len(rows) != len(VARIANTS) or any(variants.count(variant) != 1 for variant in VARIANTS):
            problems.append("expected one scheduled trial for each variant")
        if not all(row["valid"] for row in rows):
            problems.append("block contains an invalid trial")
        if any(len({row[key] for row in rows if row.get(key)}) > 1
               for key in ("pacing", "instrumentation")):
            problems.append("mixed pacing or release instrumentation")
        if len({row.get("generator", "python") for row in rows}) > 1:
            problems.append("mixed client generators")
        if len({row.get("library_sha256", "") for row in rows}) > 1:
            problems.append("mixed compiled library SHA-256 fingerprints")
        if len({(row["warmup"], row["count"]) for row in rows if row["valid"]}) > 1:
            problems.append("different warm-up or measured counts")
        if problems:
            reason = "; ".join(problems)
            for row in rows:
                row["pairing_reason"] = reason
            continue

        modes = {row["variant"]: row for row in rows}
        direct = modes["direct"]
        condition = {key: direct.get(key, "") for key in COMPARISON}
        for variant in VARIANTS:
            row = modes[variant]
            grouped[tuple(condition.values()), variant].append(row)
            if variant != "direct":
                pairs.append(dict(
                    {**metadata, **condition}, block=direct["block"], direct_id=direct["id"],
                    variant=variant, variant_id=row["id"],
                    **{f"{key}_delta_vs_direct": row[key] - direct[key]
                       for key in METRICS if key in row and key in direct},
                ))

    planned = defaultdict(set)
    valid = defaultdict(set)
    for row in runs:
        if row["variant"] in VARIANTS and all(integer(row[key]) for key in ("block", *CONDITION)):
            key = (tuple(row.get(key, "") for key in COMPARISON), row["variant"])
            planned[key].add(row["block"])
            if row["valid"]:
                valid[key].add(row["block"])

    summary = []
    for conditions, variant in sorted(planned, key=lambda key: (key[0], VARIANTS.index(key[1]))):
        key = conditions, variant
        rows = grouped.get(key, ())
        entry = dict({**metadata, **dict(zip(COMPARISON, conditions))}, variant=variant,
                     planned_blocks=len(planned[key]), valid_blocks=len(valid[key]), paired_blocks=len(rows))
        for metric in METRICS:
            samples = [row[metric] for row in rows if metric in row]
            if samples:
                for stat, value in (("median", median(samples)), ("min", min(samples)), ("max", max(samples))):
                    entry[f"{metric}_{stat}"] = value
        summary.append(entry)
    return summary, pairs


def write_csv(path, fields, rows):
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def draw_figures(output, metadata, summary):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D
    from matplotlib.transforms import offset_copy

    figures = (
        ("p99.png", "99th-percentile request latency", (("p99_us", "p99 latency from intended arrival (µs)"),)),
        ("cpu.png", "Server CPU per validated measured request", (
            ("guest_cpu_us_per_request", "Guest event-loop thread (µs/request)"),
            ("runtime_cpu_us_per_request", "Host runtime process (µs/request)"),
        )),
        ("iokernel_cpu.png", "Iokernel CPU per validated measured request", (
            ("iokernel_cpu_us_per_request", "Host iokernel process (µs/request)"),
        )),
    )
    styles = (("#17609c", "o"), ("#a65200", "s"), ("#187454", "^"))
    scope = f"{metadata['analysis_scope'].capitalize()} study · {metadata['backend'].upper()} backend"
    facets = defaultdict(list)
    for row in summary:
        if not integer(row["rate"], 1):
            continue
        facet = (
            row["registered"], row["active"], row["size"],
            Fraction(row["warmup"], row["rate"]), Fraction(row["count"], row["rate"]),
            *(row[key] for key in TREATMENT),
        )
        facets[facet].append(row)

    for filename, title, metrics in figures:
        heading = f"{title}\n{scope}"
        if not facets:
            fig = plt.figure(figsize=(8.6, 2.8), layout="constrained")
            fig.suptitle(heading)
            fig.text(0.5, 0.44, "No complete, valid, comparable triplets", ha="center")
        else:
            columns = len(metrics) if len(metrics) > 1 else min(2, len(facets))
            rows = (len(facets) * len(metrics) + columns - 1) // columns
            fig, axes = plt.subplots(rows, columns, figsize=(6 * columns, 3.5 * rows + 1.4),
                                     layout="constrained", squeeze=False)
            fig.suptitle(f"{heading}\nMedians and observed min–max across paired blocks")
            panels = [(facet, group, metric, label)
                      for facet, group in sorted(facets.items()) for metric, label in metrics]
            for ax, (facet, group, metric, label) in zip(axes.flat, panels):
                (registered, active, size, warmup_seconds, measure_seconds,
                 generator, pacing, instrumentation, library_sha256) = facet
                timing_label = {"release_ns": "release timestamps", "legacy": "legacy timestamps"}.get(
                    instrumentation, "timestamps unknown"
                )
                library_label = f"\nLibrary SHA-256 {library_sha256}" if library_sha256 else ""
                paired_counts = {}
                for row in group:
                    paired_counts[row["rate"]] = row["paired_blocks"]
                for index, (variant, (color, marker)) in enumerate(zip(VARIANTS, styles)):
                    points = [row for row in group if row["variant"] == variant and row["paired_blocks"]]
                    if not points:
                        continue
                    middles = [row[f"{metric}_median"] for row in points]
                    low = [mid - row[f"{metric}_min"] for mid, row in zip(middles, points)]
                    high = [row[f"{metric}_max"] - mid for mid, row in zip(middles, points)]
                    line, caps, bars = ax.errorbar(
                        [row["rate"] for row in points], middles, yerr=[low, high],
                        color=color, marker=marker, linestyle="none", capsize=3,
                    )
                    # Offset artists after errorbar has registered the data limits.
                    transform = offset_copy(ax.transData, fig=fig, x=6 * (index - 1), units="points")
                    for artist in (line, *caps, *bars):
                        artist.set_transform(transform)
                ax.set_title(f"{size:,} B · {registered:,} registered · {active:,} active\n"
                             f"{warmup_seconds} s warm-up · {measure_seconds} s measured\n"
                             f"{generator} · {pacing or 'unknown'} pacing · {timing_label}{library_label}",
                             fontsize=10)
                ax.set(xlabel="Offered load (requests/s)", ylabel=label, ylim=(0, None))
                rates = sorted(paired_counts)
                ax.set_xticks(rates, [f"{rate:,}\npaired n={paired_counts[rate]}" for rate in rates])
                if not any(paired_counts.values()):
                    ax.text(0.5, 0.48, "No complete, valid, comparable triplets",
                            ha="center", transform=ax.transAxes)
                ax.grid(axis="y", alpha=0.25)
            for ax in list(axes.flat)[len(panels):]:
                ax.set_visible(False)
            handles = [Line2D([], [], color=color, marker=marker, linestyle="none", label=variant)
                       for variant, (color, marker) in zip(VARIANTS, styles)]
            fig.legend(handles=handles, loc="outside lower center", ncol=len(VARIANTS), frameon=False)
        fig.savefig(output / filename, dpi=150)
        plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("study", type=Path, help="directory containing study.json")
    parser.add_argument("--output", type=Path, required=True, help="new analysis directory")
    args = parser.parse_args()
    try:
        if args.output.exists() or args.output.is_symlink():
            raise FileExistsError(f"output already exists: {args.output}")
        study = args.study.resolve(strict=True)
        metadata, cases = read_study(study)
        runs = [Trial(study, metadata, case).analyze() for case in cases]
        summary, pairs = paired_results(runs, metadata)
        with tempfile.TemporaryDirectory(prefix="junction-analysis-") as directory:
            stage = Path(directory)
            cache = stage / "matplotlib"
            cache.mkdir()
            os.environ["MPLCONFIGDIR"] = str(cache)
            write_csv(stage / "runs.csv", RUN_FIELDS, runs)
            write_csv(stage / "summary.csv", SUMMARY_FIELDS, summary)
            write_csv(stage / "paired.csv", PAIRED_FIELDS, pairs)
            draw_figures(stage, metadata, summary)
            args.output.mkdir()
            for artifact in stage.iterdir():
                if artifact.is_file():
                    with (args.output / artifact.name).open("xb") as dest, artifact.open("rb") as source:
                        shutil.copyfileobj(source, dest)
    except (OSError, ValueError, ImportError, RecursionError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    print(f"Wrote {len(runs)} scheduled runs ({sum(row['valid'] for row in runs)} valid) "
          f"and {len(pairs) // 2} paired blocks to {args.output}")


if __name__ == "__main__":
    main()

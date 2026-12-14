#!/usr/bin/env python3
"""Collect causal clock witnesses and cut an interior perf -k mono window.

Each triple records the client before the server read was requested, the
server clock read, and the client after the server reply was received. Only
timestamps from the same clock are compared. The bounds stay in server time.
"""

import argparse
from array import array
import csv
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import re
import selectors
import shlex
import subprocess
import sys
import tempfile
import time


CLOCK = "CLOCK_MONOTONIC"
STARTUP_TIMEOUT = 10
SAMPLE_TIMEOUT = 3
MAX_REPLY = 4096
ROLES = ("client", "server")

# This program is sent as a single safely quoted argument to remote Python.
# The kernel alarm still bounds its lifetime if the transport stops reading.
CLOCK_SERVICE = """\
import json
import os
import signal
import socket
import sys
import time

signal.signal(signal.SIGALRM, signal.SIG_DFL)
signal.alarm(int(sys.argv[1]))
identity = {
    "hostname": socket.gethostname(), "pid": os.getpid(),
    "clock": "CLOCK_MONOTONIC", "boot_id": None, "time_namespace": None,
}
time.clock_gettime_ns(time.CLOCK_MONOTONIC)
if sys.platform == "linux":
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as source:
            identity["boot_id"] = source.read(64).strip()
    except OSError:
        pass
    try:
        identity["time_namespace"] = os.readlink("/proc/self/ns/time")
    except OSError:
        pass
print(json.dumps(identity), flush=True)
while True:
    line = sys.stdin.buffer.readline(64)
    if not line:
        break
    seq, step = line.decode("ascii").rstrip("\\n").split()
    stamp = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
    print(json.dumps({"seq": int(seq), "step": step, "ns": stamp}), flush=True)
"""


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def invalid_constant(value):
    raise ValueError(f"invalid JSON number {value}")


def json_object(data, label):
    try:
        value = json.loads(data, object_pairs_hook=unique_object,
                           parse_constant=invalid_constant)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{label}: {exc}") from exc
    return require_object(value, label)


def require_object(value, label):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    return value


def integer(value, label, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError(f"{label} must be an integer >= {minimum}")
    return value


def nonempty_string(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")
    return value


def write_json(path, value):
    # Publish a complete file, with no replacement if the destination exists.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent) as output:
        json.dump(value, output, indent=2, sort_keys=True)
        output.write("\n")
        output.flush()
        os.link(output.name, path)


def clock_commands(deployment, seconds):
    lifetime = seconds + STARTUP_TIMEOUT + SAMPLE_TIMEOUT + 6
    service = ["-I", "-u", "-c", CLOCK_SERVICE, str(lifetime)]
    if deployment is None:
        return {role: {"endpoint": None, "ssh_port": None,
                       "command": [sys.executable, *service]} for role in ROLES}

    config = json_object(deployment.read_bytes(), "deployment")
    options = ["ssh", "-F", "/dev/null", "-T",
               "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
               "-o", "ConnectTimeout=5", "-o", "ConnectionAttempts=1",
               "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no",
               "-o", "ForwardX11=no", "-o", "ControlMaster=no", "-o", "ControlPath=none",
               "-o", "ForkAfterAuthentication=no", "-o", "PermitLocalCommand=no",
               "-o", "UpdateHostKeys=no", "-o", "VerifyHostKeyDNS=no",
               "-o", "StdinNull=no", "-o", "EscapeChar=none"]
    remote = shlex.join(["python3", *service])
    commands = {}
    for role in ROLES:
        key = f"{role}_ssh"
        target = config.get(key)
        if not isinstance(target, str):
            raise ValueError(f"{key} must be a plain user@hostname")
        match = re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*@([^@]+)", target)
        hostname = match.group(1).removesuffix(".") if match else ""
        if len(hostname) > 253 or any(
            not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
            for label in hostname.split(".")
        ):
            raise ValueError(f"{key} must be a plain user@hostname")
        port_key = f"{role}_port"
        port = integer(config.get(port_key, 22), port_key, 1)
        if port > 65535:
            raise ValueError(f"{port_key} must be <= 65535")
        commands[role] = {"endpoint": target, "ssh_port": port,
                          "command": [*options, "-p", str(port), "--", target, remote]}
    return commands


def wait_ready(fd, event, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("clock service deadline exceeded")
    with selectors.DefaultSelector() as selector:
        selector.register(fd, event)
        if not selector.select(remaining):
            raise TimeoutError("clock service deadline exceeded")


class ClockService:
    def __init__(self, command):
        self.pending = bytearray()
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, bufsize=0)

    def read_reply(self, deadline):
        fd = self.process.stdout.fileno()
        while True:
            if time.monotonic() >= deadline:
                raise TimeoutError("clock service reply deadline exceeded")
            end = self.pending.find(b"\n")
            if end >= 0:
                reply = bytes(self.pending[:end])
                del self.pending[:end + 1]
                return json_object(reply, "clock service reply")
            remaining = MAX_REPLY - len(self.pending)
            if remaining == 0:
                raise ValueError("clock service reply exceeds size limit")
            wait_ready(fd, selectors.EVENT_READ, deadline)
            try:
                chunk = os.read(fd, remaining)
            except BlockingIOError:
                continue
            if not chunk:
                raise EOFError("clock service closed its reply stream")
            self.pending.extend(chunk)

    def start(self, deadline):
        os.set_blocking(self.process.stdin.fileno(), False)
        os.set_blocking(self.process.stdout.fileno(), False)
        identity = self.read_reply(deadline)
        if identity.get("clock") != CLOCK:
            raise ValueError("clock service reported an unexpected clock")
        return {
            "hostname": nonempty_string(identity.get("hostname"), "clock hostname"),
            "pid": integer(identity.get("pid"), "clock PID", 1),
            "clock": CLOCK,
            "boot_id": identity.get("boot_id"),
            "time_namespace": identity.get("time_namespace"),
        }

    def stamp(self, seq, step, deadline):
        fd = self.process.stdin.fileno()
        request = f"{seq} {step}\n".encode("ascii")
        while request:
            wait_ready(fd, selectors.EVENT_WRITE, deadline)
            try:
                request = request[os.write(fd, request):]
            except BlockingIOError:
                continue
        reply = self.read_reply(deadline)
        if integer(reply.get("seq"), "reply sequence") != seq or reply.get("step") != step:
            raise ValueError(f"unexpected reply for sequence {seq} ({step})")
        return integer(reply.get("ns"), "clock timestamp")

    def stop(self):
        """Reap only this process. The remote service also has its own alarm."""
        process = self.process
        try:
            try:
                return process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
            raise TimeoutError("clock service required forced teardown")
        finally:
            process.stdout.close()


def check_order(row, previous):
    if row["client_before_ns"] > row["client_after_ns"]:
        raise ValueError("client clock regressed within a witness")
    if previous is not None and (
        row["seq"] <= previous["seq"] or row["server_ns"] <= previous["server_ns"]
        or row["client_before_ns"] <= previous["client_after_ns"]
    ):
        raise ValueError("witness rows are out of order")


def collect(args):
    mode = "local" if args.local else "ssh"
    commands = clock_commands(args.deployment, args.seconds)
    output = args.output
    output.mkdir(mode=0o700)
    metadata = {"mode": mode, "clock": CLOCK, "seconds": args.seconds,
                "period_ms": args.period_ms, **commands}
    metadata_path = output / "metadata.json"
    status = {"complete": False, "count": 0, "mode": mode, "errors": [], "exits": {}}
    errors = status["errors"]
    clocks = {}
    stage = "opening witness file"
    try:
        with (output / "witness.jsonl").open("x", encoding="utf-8") as evidence:
            deadline = time.monotonic() + STARTUP_TIMEOUT
            for role in ROLES:
                stage = f"launching {role} clock service"
                clocks[role] = ClockService(commands[role]["command"])
                metadata[role]["transport_pid"] = clocks[role].process.pid
            for role, clock in clocks.items():
                stage = f"waiting for {role} clock identity"
                metadata[role].update(clock.start(deadline))
            stage = "writing metadata"
            write_json(metadata_path, metadata)

            sample_at = time.monotonic()
            end = sample_at + args.seconds
            previous = None
            while True:
                stage = "waiting for next sample"
                now = time.monotonic()
                if now < min(sample_at, end):
                    time.sleep(min(sample_at, end) - now)
                now = time.monotonic()
                if now >= end:
                    break
                sample_at = now + args.period_ms / 1000
                deadline = now + SAMPLE_TIMEOUT
                seq = status["count"] + 1
                row = {"seq": seq}
                for key, role, step in (("client_before_ns", "client", "before"),
                                        ("server_ns", "server", "server"),
                                        ("client_after_ns", "client", "after")):
                    stage = f"sequence {seq}, {role} {step} timestamp"
                    row[key] = clocks[role].stamp(seq, step, deadline)
                stage = f"recording sequence {seq}"
                check_order(row, previous)
                evidence.write(json.dumps(row) + "\n")
                evidence.flush()
                status["count"] += 1
                previous = row
    except (ValueError, OSError, EOFError, KeyboardInterrupt) as exc:
        errors.append(f"{stage}: {type(exc).__name__}: {exc}")
    finally:
        for role, clock in clocks.items():
            if clock.process.poll() == 0:
                errors.append(f"{role} clock service exited before its input was closed")
            try:
                clock.process.stdin.close()
            except OSError as exc:
                errors.append(f"closing {role} clock input: {exc}")
        for role, clock in clocks.items():
            try:
                code = clock.stop()
                if code != 0:
                    errors.append(f"{role} clock service exited with status {code}")
            except (OSError, subprocess.TimeoutExpired) as exc:
                errors.append(f"stopping {role} clock service: {exc}")
            status["exits"][role] = clock.process.returncode
        if not status["count"] and not errors:
            errors.append("no complete witness exchanges")
        if not metadata_path.exists():
            write_json(metadata_path, metadata)
        status["complete"] = not errors
        write_json(output / "status.json", status)
    if errors:
        raise ValueError("\n".join(errors))


class Evidence:
    """Hash the same bytes that validation consumes, including CSV and JSONL."""

    def __init__(self, collection, case):
        self.roots = {"collection": collection, "case": case}
        self.fingerprints = {}

    def path(self, name):
        root, path = name.split("/", 1)
        return self.roots[root] / path

    def object(self, name):
        data = self.path(name).read_bytes()
        self.fingerprints[name] = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        return json_object(data, name)

    def lines(self, name):
        digest = hashlib.sha256()
        size = 0
        with self.path(name).open("rb") as source:
            for line in source:
                size += len(line)
                digest.update(line)
                yield line.decode("utf-8")
        self.fingerprints[name] = {"bytes": size, "sha256": digest.hexdigest()}

    def check_client_artifacts(self, execution):
        if "artifacts" not in execution:
            return
        artifacts = require_object(execution["artifacts"], "execution artifacts")
        for name in ("client/summary.json", "client/requests.csv"):
            if name not in artifacts:
                raise ValueError(f"execution artifacts missing {name} fingerprint")
            saved = require_object(artifacts[name], f"{name} fingerprint")
            size = integer(saved.get("bytes"), f"{name} fingerprint byte count", 1)
            actual = self.fingerprints[f"case/{name}"]
            if size != actual["bytes"] or saved.get("sha256") != actual["sha256"]:
                raise ValueError(f"{name} does not match the execution artifact fingerprint")


def require_success(record, label):
    if record.get("complete") is not True or record.get("errors", []) != [] or record.get("error"):
        raise ValueError(f"{label} is incomplete or reports errors")


def trial_identity(*records):
    identities = set()
    for record in records:
        for key in ("id", "case_id", "trial_id"):
            if key in record:
                identities.add(nonempty_string(record[key], key))
    if len(identities) > 1:
        raise ValueError("trial identities disagree")
    return next(iter(identities), None)


def check_clock_identities(metadata, execution, plan):
    node_names = require_object(execution.get("node_names", {}), "execution node names")
    endpoints = require_object(plan.get("endpoints", {}), "execution plan endpoints")
    for role in ROLES:
        identity = require_object(metadata.get(role), f"{role} clock identity")
        hostname = nonempty_string(identity.get("hostname"), f"{role} clock hostname")
        if identity.get("clock", CLOCK) != CLOCK:
            raise ValueError(f"unexpected {role} clock")
        if role in node_names:
            node = nonempty_string(node_names[role], f"execution {role} node name")
            if hostname.removesuffix(".").lower() != node.removesuffix(".").lower():
                raise ValueError(f"{role} clock hostname disagrees with execution node name")
        if role in endpoints:
            endpoint = require_object(endpoints[role], f"execution plan {role} endpoint")
            target = nonempty_string(endpoint.get("ssh"), f"execution plan {role} SSH target")
            port = integer(endpoint.get("port"), f"execution plan {role} SSH port", 1)
            witness_port = integer(identity.get("ssh_port"), f"{role} clock SSH port", 1)
            if port > 65535 or target != identity.get("endpoint") or port != witness_port:
                raise ValueError(f"{role} clock endpoint disagrees with execution plan")


def check_status_counts(record, expected, label):
    if "status_counts" not in record:
        return
    counts = require_object(record["status_counts"], f"{label} status_counts")
    for status, count in counts.items():
        if status != "ok" and integer(count, f"{label} {status} count") != 0:
            raise ValueError(f"{label} reports {status} failures")
    ok = integer(counts.get("ok", 0), f"{label} ok count")
    if expected is not None and ok != expected:
        raise ValueError(f"{label} ok count disagrees with requested count")


def check_failure_counts(record, label):
    for key in ("failed", "failures", "failure_count"):
        if key in record and integer(record[key], f"{label} {key}") != 0:
            raise ValueError(f"{label} reports failures")


def check_trial(case, execution, summary):
    require_success(execution, "trial execution")
    for key in ("server_exit", "client_exit"):
        if integer(execution.get(key), key) != 0:
            raise ValueError(f"trial {key} was nonzero")
    require_success(summary, "client summary")
    if summary.get("errors") != []:
        raise ValueError("client summary must include an empty errors list")
    check_failure_counts(summary, "client summary")

    config = require_object(summary.get("config"), "client config")
    for key in ("registered", "active", "size", "warmup", "count"):
        minimum = 0 if key == "warmup" else 1
        if integer(case.get(key), f"case {key}", minimum) != integer(
            config.get(key), f"client {key}", minimum
        ):
            raise ValueError(f"case and client {key} disagree")
    if case["active"] > case["registered"]:
        raise ValueError("active connections exceed registered connections")
    for record in (case, config):
        rate = record.get("rate")
        if type(rate) not in (int, float) or not math.isfinite(rate) or rate <= 0:
            raise ValueError("request rate must be finite and positive")
    if case["rate"] != config["rate"]:
        raise ValueError("case and client request rates disagree")
    if "pacing" in case and case["pacing"] != config.get("pacing"):
        raise ValueError("case and client pacing disagree")

    phases = require_object(summary.get("phases"), "client phases")
    for name, expected in (("warmup", case["warmup"]), ("measure", case["count"])):
        if name == "warmup" and expected == 0 and name not in phases:
            continue
        phase = require_object(phases.get(name), f"{name} summary")
        for key in ("elapsed_ns", "thread_cpu_ns"):
            if key in phase:
                integer(phase[key], f"{name} {key}")
        # Every validated CSV row must include a send timestamp.
        for key in ("requested", "validated", "sent"):
            if key == "sent" and key not in phase:
                continue
            if integer(phase.get(key), f"{name} {key}") != expected:
                raise ValueError(f"{name} {key} disagrees with case count")
        if phase.get("complete", True) is not True or phase.get("errors", []) != []:
            raise ValueError(f"{name} summary reports errors")
        check_failure_counts(phase, f"{name} summary")
        check_status_counts(phase, expected, name)
    check_status_counts(summary, case["warmup"] + case["count"], "client")

    for record, label in ((summary, "client teardown"), (phases, "client teardown phase")):
        if "teardown" not in record:
            continue
        teardown = require_object(record["teardown"], label)
        if (teardown.get("complete", True) is not True
                or teardown.get("errors", []) != [] or teardown.get("error")):
            raise ValueError(f"{label} reports errors")
        check_failure_counts(teardown, label)
        check_status_counts(teardown, None, label)
        ok_count = teardown.get("status_counts", {}).get("ok")
        if "status" in teardown:
            if teardown["status"] != "ok" or ok_count == 0:
                raise ValueError(f"{label} status is unsuccessful or contradicts its counts")
        elif not ok_count:
            raise ValueError(f"{label} lacks a successful status")


def csv_integer(row, key, label):
    value = row[key]
    if not re.fullmatch(r"[0-9]+", value):
        raise ValueError(f"{label}: {key} must be a nonnegative integer")
    return int(value)


def measured_bounds(evidence, case, rate):
    warmup = case["warmup"]
    total = warmup + case["count"]
    rows = csv.reader(evidence.lines("case/client/requests.csv"), strict=True)
    fields = next(rows, [])
    required = {"index", "phase", "connection", "status", "intended_ns", "send_ns", "complete_ns"}
    if not required.issubset(fields) or len(set(fields)) != len(fields):
        raise ValueError("requests CSV has missing or duplicate columns")
    if total > 5_000_000 or max(warmup, case["count"]) > 4_000_000:
        raise ValueError("profile case exceeds the supported request bounds")
    seen = bytearray(total)
    intended_by_index = array("Q", [0]) * total
    send_by_index = array("Q", [0]) * total
    complete_by_index = array("Q", [0]) * total
    first_complete = None
    last_intended = None
    warmup_end = 0
    for values in rows:
        label = f"requests CSV row ending at line {rows.line_num}"
        if len(values) != len(fields):
            raise ValueError(f"{label}: invalid column count")
        row = dict(zip(fields, values))
        index = csv_integer(row, "index", label)
        if index >= total or seen[index]:
            raise ValueError(f"{label}: unexpected or duplicate index {index}")
        measured = index >= warmup
        phase, phase_index = ("measure", index - warmup) if measured else ("warmup", index)
        if row["phase"] != phase or row["status"] != "ok":
            raise ValueError(f"{label}: unexpected phase or request status")
        if csv_integer(row, "connection", label) != phase_index % case["active"]:
            raise ValueError(f"{label}: incorrect connection for request {index}")

        intended = csv_integer(row, "intended_ns", label)
        sent = csv_integer(row, "send_ns", label)
        complete = csv_integer(row, "complete_ns", label)
        release = csv_integer(row, "release_ns", label) if "release_ns" in row else intended
        if not intended <= release <= sent <= complete:
            raise ValueError(f"{label}: timestamps are out of order")
        for key, expected in (("bytes_sent", case["size"]),
                              ("latency_ns", complete - intended),
                              ("send_lag_ns", sent - intended)):
            if key in row and csv_integer(row, key, label) != expected:
                raise ValueError(f"{label}: {key} must equal {expected}")
        if complete > 2**64 - 1:
            raise ValueError(f"{label}: timestamp outside uint64 range")
        seen[index] = 1
        intended_by_index[index] = intended
        send_by_index[index] = sent
        complete_by_index[index] = complete
        if measured:
            first_complete = complete if first_complete is None else min(first_complete, complete)
            last_intended = intended if last_intended is None else max(last_intended, intended)
        else:
            warmup_end = max(warmup_end, complete)
    if 0 in seen:
        raise ValueError("requests CSV does not contain every scheduled request")
    if warmup_end > intended_by_index[warmup]:
        raise ValueError("requests CSV disagrees with client phase ordering")
    # Match echo_client.py's exact offsets from the first arrival of each phase.
    interval = 1_000_000_000 / Fraction(str(rate))
    for start, stop in ((0, warmup), (warmup, total)):
        for index in range(start + 1, stop):
            offset = (index - start) * interval.numerator // interval.denominator
            previous = index - case["active"]
            if previous >= start and (send_by_index[index] < send_by_index[previous]
                                      or complete_by_index[index] < complete_by_index[previous]):
                raise ValueError(f"requests CSV: per-connection FIFO order violated at index {index}")
            if intended_by_index[index] != intended_by_index[start] + offset:
                raise ValueError(f"requests CSV: intended_ns for request {index} disagrees with schedule")
    if first_complete >= last_intended:
        raise ValueError("measured requests do not leave a strictly interior interval")
    return first_complete, last_intended


def witness_bounds(evidence, status, first_complete, last_intended):
    require_success(status, "collector status")
    if "exits" in status:
        exits = require_object(status["exits"], "clock service exits")
        for role in ROLES:
            if integer(exits.get(role), f"{role} clock service exit") != 0:
                raise ValueError(f"{role} clock service exit was nonzero")
    expected = integer(status.get("count"), "witness count", 2)
    lo = hi = previous = None
    count = 0
    for count, line in enumerate(evidence.lines("collection/witness.jsonl"), 1):
        if not line.endswith("\n"):
            raise ValueError(f"witness row {count} is incomplete")
        label = f"witness row {count}"
        row = json_object(line, label)
        for key in ("seq", "client_before_ns", "server_ns", "client_after_ns"):
            integer(row.get(key), f"{label} {key}")
        check_order(row, previous)
        previous = row
        # Strict client-clock inequalities establish causal bounds in server time.
        if lo is None and row["client_before_ns"] > first_complete:
            lo = row
        if row["client_after_ns"] < last_intended:
            hi = row
    if count != expected:
        raise ValueError("witness count disagrees with collector status")
    if lo is None or hi is None or lo["seq"] >= hi["seq"] or lo["server_ns"] >= hi["server_ns"]:
        raise ValueError("insufficient evidence for two distinct interior server bounds")
    return lo, hi


def cut(args):
    evidence = Evidence(args.collection, args.case)
    metadata = evidence.object("collection/metadata.json")
    status = evidence.object("collection/status.json")
    case = evidence.object("case/case.json")
    execution = evidence.object("case/execution.json")
    summary = evidence.object("case/client/summary.json")
    mode = nonempty_string(status.get("mode"), "collector mode")
    if metadata.get("mode") != mode or metadata.get("clock") != CLOCK:
        raise ValueError("collector metadata does not match the capture mode or clock")
    plan = require_object(execution.get("plan", {}), "execution plan")
    identity = trial_identity(case, execution, plan, summary, metadata, status)
    check_clock_identities(metadata, execution, plan)
    check_trial(case, execution, summary)
    first_complete, last_intended = measured_bounds(evidence, case, summary["config"]["rate"])
    evidence.check_client_artifacts(execution)
    lo, hi = witness_bounds(evidence, status, first_complete, last_intended)
    window = {
        "clock": CLOCK, "mode": mode, "lo_ns": lo["server_ns"], "hi_ns": hi["server_ns"],
        "lo_seq": lo["seq"], "hi_seq": hi["seq"], "first_complete_ns": first_complete,
        "last_intended_ns": last_intended, "elapsed_ns": hi["server_ns"] - lo["server_ns"],
        "source_sha256": {name: info["sha256"] for name, info in evidence.fingerprints.items()},
    }
    if identity is not None:
        window["case_id"] = identity
    write_json(args.output, window)


def bounded_int(minimum, maximum):
    def parse(value):
        number = int(value)
        if not minimum <= number <= maximum:
            raise argparse.ArgumentTypeError(f"must be in {minimum}..{maximum}")
        return number
    return parse


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="subcommand", required=True)
    collection = subcommands.add_parser("collect", help="record serial clock exchanges")
    source = collection.add_mutually_exclusive_group(required=True)
    source.add_argument("--deployment", type=Path,
                        help="JSON with client_ssh, server_ssh, and optional client_port/server_port")
    source.add_argument("--local", action="store_true", help="start two local Python services")
    collection.add_argument("--seconds", type=bounded_int(1, 300), required=True)
    collection.add_argument("--period-ms", type=bounded_int(50, 1000), required=True)
    collection.add_argument("--output", type=Path, metavar="NEWDIR", required=True)
    collection.set_defaults(run=collect)
    window = subcommands.add_parser("cut", help="derive a strictly interior server clock window")
    window.add_argument("--collection", type=Path, required=True)
    window.add_argument("--case", type=Path, required=True)
    window.add_argument("--output", type=Path, metavar="NEWFILE", required=True)
    window.set_defaults(run=cut)
    args = parser.parse_args()
    try:
        args.run(args)
    except (OSError, ValueError, OverflowError, csv.Error) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()

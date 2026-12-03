#!/usr/bin/env python3
"""Run a Linux TCP generator calibration control from an OpenSSH controller."""

import argparse
from contextlib import contextmanager
import csv
import ipaddress
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import signal
import subprocess
import sys
import threading
import time

# Import project helpers without creating a cache on a dry run.
sys.dont_write_bytecode = True
from echo_client import NS_PER_SECOND, REQUEST_FIELDS, SETUP_TIMEOUT_SECONDS, TEARDOWN_TIMEOUT_SECONDS
from run_study import (
    CLIENT_KILL_GRACE, CLIENT_REQUESTS, CLIENT_RESOURCE, CLIENT_SUMMARY,
    CONTROL_TIMEOUT, MAX_COMPILED_PHASE_REQUESTS, MAX_COMPILED_REQUESTS,
    MAX_RATE, MAX_REGISTERED, MAX_REQUESTS, MAX_WATCHDOG_SECONDS,
    READY_TIMEOUT, RETRIEVAL_TIMEOUT, StudyError, artifact_fingerprint,
    choice, component, endpoint, integer, read_object, remote_path, ssh_argv,
    utc_now, write_json,
)


PEER_LOG = "peer/server.log"
PEER_SUMMARY = "peer/summary.json"
MATCHED = ("port", "registered", "active", "size", "warmup", "count")
ARTIFACTS = {
    "server": ((PEER_LOG, "server.log"), (PEER_SUMMARY, PEER_SUMMARY)),
    "client": tuple((name, name) for name in (CLIENT_SUMMARY, CLIENT_REQUESTS, CLIENT_RESOURCE)),
}


@contextmanager
def defer_interrupt():
    """Deliver SIGINT once child ownership and its receipt agree."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.getsignal(signal.SIGINT)
    pending = []
    if previous == signal.SIG_IGN:
        yield
        return
    signal.signal(signal.SIGINT, lambda number, frame: pending.append(number))
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
        if pending:
            signal.raise_signal(signal.SIGINT)


def watchdog(seconds, *argv):
    return ["timeout", f"--kill-after={CLIENT_KILL_GRACE}s", f"{seconds}s", *argv]


def make_plan(config):
    key = component(config, "study_key")
    server, server_host = endpoint(config, "server")
    client, client_host = endpoint(config, "client")
    server_root = remote_path(config, "server_root")
    client_root = remote_path(config, "client_root")
    peer_ip = config.get("peer_ip")
    if not isinstance(peer_ip, str):
        raise StudyError("peer_ip must be a literal IPv4 address")
    peer_ip = str(ipaddress.IPv4Address(peer_ip))
    worker_cpus = config.get("worker_cpus")
    if (not isinstance(worker_cpus, list) or not worker_cpus
            or any(type(cpu) is not int or cpu < 0 for cpu in worker_cpus)
            or len(set(worker_cpus)) != len(worker_cpus)):
        raise StudyError("worker_cpus must be a nonempty list of distinct nonnegative CPU IDs")
    client_cpu = integer(config, "client_cpu", 0)
    port = integer(config, "port", 1, 65535)
    registered = integer(config, "registered", 1, MAX_REGISTERED)
    active = integer(config, "active", 1, min(registered, 64))
    size = integer(config, "size")
    if size not in (64, 4096):
        raise StudyError("size must be 64 or 4096")
    generator = choice(config, "generator", ("python", "c-poll-v1"))
    compiled = generator == "c-poll-v1"
    phase_limit = MAX_COMPILED_PHASE_REQUESTS if compiled else MAX_REQUESTS
    total_limit = MAX_COMPILED_REQUESTS if compiled else MAX_REQUESTS
    warmup = integer(config, "warmup", 0, phase_limit)
    count = integer(config, "count", 1, phase_limit)
    rows = warmup + count
    if rows > total_limit:
        raise StudyError(f"warmup and count together must be at most {total_limit} for {generator}")
    rate = integer(config, "rate", 1, MAX_RATE)
    drain = config.get("drain_seconds")
    if type(drain) not in (int, float) or not 0 < drain <= MAX_WATCHDOG_SECONDS:
        raise StudyError(f"drain_seconds must be positive and at most {MAX_WATCHDOG_SECONDS}")

    offered = (rows + rate - 1) // rate
    phases = offered + math.ceil(2 * drain) + TEARDOWN_TIMEOUT_SECONDS
    peer_timeout = READY_TIMEOUT + SETUP_TIMEOUT_SECONDS + phases + CONTROL_TIMEOUT
    server_timeout = peer_timeout + CONTROL_TIMEOUT
    # Both generators write CSV and compute phase summaries after closing TCP.
    client_timeout = SETUP_TIMEOUT_SECONDS + phases + CONTROL_TIMEOUT + math.ceil(rows / 20_000)
    if max(server_timeout, client_timeout) > MAX_WATCHDOG_SECONDS:
        raise StudyError(f"computed workload watchdog exceeds {MAX_WATCHDOG_SECONDS}s")

    server_dir = server_root / "controls" / key / "server"
    client_dir = client_root / "controls" / key / "client"
    peer_script = str(server_root / "bench/calibration_peer.py")
    client_script = str(client_root / "bench" / ("fast_client.py" if compiled else "echo_client.py"))
    client_sources = [client_script]
    if compiled:
        client_sources.append(str(client_root / "bench/echo_client.py"))
    matched = []
    for option, value in zip(MATCHED, (port, registered, active, size, warmup, count)):
        matched.extend((f"--{option}", str(value)))
    return {
        "study_key": key,
        "purpose": "development" if server_host == client_host else "calibration",
        "endpoints": {
            "server": dict(server, host=server_host, run_dir=str(server_dir)),
            "client": dict(client, host=client_host, run_dir=str(client_dir)),
        },
        "sources": {"server": [peer_script], "client": client_sources},
        "peer_timeout": peer_timeout,
        "server_timeout": server_timeout,
        "client_timeout": client_timeout,
        "csv_retrieval_timeout": RETRIEVAL_TIMEOUT + math.ceil(rows / 12_000),
        "server_argv": watchdog(
            server_timeout, "python3", peer_script, "--bind", peer_ip, *matched,
            "--timeout", str(peer_timeout), "--worker-cpus", ",".join(map(str, worker_cpus)),
            "--output", str(server_dir / "peer"),
        ),
        "client_argv": watchdog(
            client_timeout, "env", "LC_ALL=C",
            "/usr/bin/time", "-v", "-o", str(client_dir / CLIENT_RESOURCE),
            "taskset", "-c", str(client_cpu), "python3", client_script,
            "--host", peer_ip, *matched, "--rate", str(rate), "--drain-seconds", str(drain),
            "--pacing", "spin", "--output", str(client_dir / "client"),
        ),
    }


def require_fields(value, expected, label):
    if not isinstance(value, dict):
        raise StudyError(f"{label}: expected an object")
    for field, wanted in expected.items():
        actual = value.get(field)
        if field not in value or type(actual) is not type(wanted) or actual != wanted:
            raise StudyError(f"{label}: {field} is {actual!r}, expected {wanted!r}")


def request_lines(stream):
    # These records contain only fixed labels and bounded-width integers.
    while line := stream.readline(512):
        if not line.endswith("\n"):
            raise StudyError("client CSV has an oversized or unterminated record")
        yield line


def validate_receipts(folder, config, peer_timeout):
    peer = read_object(folder / PEER_SUMMARY)
    client = read_object(folder / CLIENT_SUMMARY)
    matched = {key: config[key] for key in MATCHED}
    require_fields(peer, {
        "complete": True, "errors": [], "client_eof_verified": True,
        "method": "client_calibration_bulk_echo",
    }, PEER_SUMMARY)
    require_fields(peer.get("config"), dict(
        matched, bind=config["peer_ip"], listening_port=config["port"],
        worker_cpus=config["worker_cpus"], timeout=float(peer_timeout), require_peer_eof=True,
    ), "peer config")
    workers = peer.get("workers")
    active = config["active"]
    if not isinstance(workers, list) or len(workers) != active:
        raise StudyError("peer worker count does not match active connections")
    cpus = config["worker_cpus"]
    warmup, extra_warmup = divmod(config["warmup"], active)
    measured, extra_measured = divmod(config["count"], active)
    for index, worker in enumerate(workers):
        cpu = cpus[index % len(cpus)]
        warmup_frames = warmup + int(index < extra_warmup)
        measured_frames = measured + int(index < extra_measured)
        byte_count = (warmup_frames + measured_frames) * config["size"]
        require_fields(worker, {
            "connection": index, "exit_code": 0, "error": None,
            "assigned_cpu": cpu, "actual_affinity": [cpu],
            "warmup_frames": warmup_frames, "measured_frames": measured_frames,
            "expected_bytes": byte_count, "echoed_bytes": byte_count,
        }, f"peer worker {index}")

    require_fields(client, {"complete": True, "errors": []}, CLIENT_SUMMARY)
    compiled = config["generator"] == "c-poll-v1"
    client_config = client.get("config")
    require_fields(client_config, dict(
        matched, host=config["peer_ip"], pacing="spin", drain_seconds=float(config["drain_seconds"]),
        rate=config["rate"] if compiled else float(config["rate"]),
    ), "client config")
    if client_config.get("generator", "python") != config["generator"]:
        raise StudyError("client receipt has the wrong generator")
    if compiled and not re.fullmatch(r"[0-9a-f]{64}", str(client_config.get("library_sha256"))):
        raise StudyError("compiled client receipt is missing its engine SHA-256")

    phases = client.get("phases")
    if not isinstance(phases, dict):
        raise StudyError("client receipt is missing phase summaries")
    for phase, count in (("warmup", config["warmup"]), ("measure", config["count"])):
        require_fields(phases.get(phase), {
            "requested": count, "sent": count, "validated": count,
            "status_counts": {"ok": count} if count else {},
        }, f"client {phase}")
    if not re.search(rb"(?:^|\n)\tExit status: 0\n\Z", (folder / CLIENT_RESOURCE).read_bytes()):
        raise StudyError("GNU time report is missing its final successful exit status")

    with (folder / CLIENT_REQUESTS).open(newline="", encoding="ascii") as stream:
        rows = csv.reader(request_lines(stream), strict=True)
        if next(rows, None) != list(REQUEST_FIELDS):
            raise StudyError("client CSV header does not match the request format")
        size = str(config["size"])
        rate = config["rate"]
        first = 0
        latest_warmup_completion_ns = 0
        for phase, count in (("warmup", config["warmup"]), ("measure", config["count"])):
            origin_ns = None
            for index in range(count):
                row = next(rows, ())
                if (len(row) != len(REQUEST_FIELDS) or row[0] != str(first + index)
                        or row[1] != phase or row[2] != str(index % active)
                        or row[8] != size or row[9] != "ok"):
                    raise StudyError(f"client CSV does not have a validated row for {phase} request {index}")
                timings = (*row[3:8], row[10])
                if not all(map(str.isdecimal, timings)):
                    raise StudyError(f"client CSV has non-integer timings for {phase} request {index}")
                intended_ns, send_ns, complete_ns, send_lag_ns, latency_ns, release_ns = map(int, timings)
                if (not intended_ns <= release_ns <= send_ns <= complete_ns
                        or send_lag_ns != send_ns - intended_ns
                        or latency_ns != complete_ns - intended_ns):
                    raise StudyError(f"client CSV has inconsistent timings for {phase} request {index}")
                if origin_ns is None:
                    origin_ns = intended_ns
                    if phase == "measure" and origin_ns < latest_warmup_completion_ns:
                        raise StudyError("client CSV starts measurement before warm-up completed")
                if intended_ns != origin_ns + index * NS_PER_SECOND // rate:
                    raise StudyError(f"client CSV violates the offered-load schedule for {phase} request {index}")
                if phase == "warmup":
                    latest_warmup_completion_ns = max(latest_warmup_completion_ns, complete_ns)
            first += count
        if next(rows, None) is not None:
            raise StudyError("client CSV has surplus request rows")


class Control:
    def __init__(self, folder, config, plan):
        self.folder = folder
        self.config = config
        self.plan = plan
        self.running = {}
        self.deadlines = {}
        self.execution = {
            "schema_version": 1, "study_key": plan["study_key"], "purpose": plan["purpose"],
            "plan": plan, "started_at": utc_now(), "finished_at": None,
            "server_exit": None, "client_exit": None, "observed_endpoints": {},
            "commands": [], "artifacts": {}, "complete": False, "errors": [],
        }

    def start(self, name, role, command, stdout=None):
        argv = ssh_argv(self.plan["endpoints"][role], command)
        record = {
            "name": name, "role": role, "ssh_argv": argv, "started_at": utc_now(),
            "stdout": stdout or f"ssh-{name}.stdout.log", "stderr": f"ssh-{name}.stderr.log",
            "finished_at": None, "returncode": None, "error": None,
        }
        self.execution["commands"].append(record)
        with defer_interrupt():
            try:
                with (self.folder / record["stdout"]).open("xb") as out, (self.folder / record["stderr"]).open("xb") as err:
                    process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                               start_new_session=True)
            except OSError as exc:
                record.update(error=str(exc), finished_at=utc_now())
                raise StudyError(f"{name}: {exc}") from exc
            self.running[name] = process, record

    def finish(self, name, seconds, *, cancel=False):
        process, record = self.running[name]
        if cancel and process.poll() is None:
            record["error"] = "controller cancelled SSH"
            process.terminate()
        try:
            status = process.wait(timeout=max(0, seconds))
        except subprocess.TimeoutExpired:
            if not record["error"]:
                record["error"] = "SSH exceeded its controller deadline"
            process.kill()
            try:
                status = process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                status = process.poll()
        with defer_interrupt():
            if status == 255:
                record["error"] = record["error"] or "SSH exited 255 without a confirmed remote status"
            elif status is None or status < 0:
                record["error"] = record["error"] or f"SSH did not exit normally (status {status})"
            record.update(returncode=status, finished_at=utc_now())
            if name in self.deadlines and record["error"] is None:
                self.execution[f"{name}_exit"] = status
            del self.running[name]
        return record

    def command(self, name, role, command, seconds=CONTROL_TIMEOUT, stdout=None):
        self.start(name, role, command, stdout)
        return self.finish(name, seconds)

    @staticmethod
    def require_success(record):
        if record["error"] or record["returncode"] != 0:
            error = record["error"] or f"SSH reported exit {record['returncode']}"
            raise StudyError(f"{record['name']}: {error} (see {record['stderr']})")

    def identify(self, role, cpus):
        sources = self.plan["sources"][role]
        digest_commands = [f"sha256sum < {shlex.quote(path)}" for path in sources]
        affinity = shlex.join([
            "python3", "-c", "import os; print(','.join(map(str, sorted(os.sched_getaffinity(0)))))",
        ])
        command = "; ".join([
            "set -eu", "uname -s", "uname -n", "uname -r", "id -u",
            'printf "%s\\n" "${SSH_CONNECTION:?}"', affinity, *digest_commands,
        ])
        record = self.command(f"identify-{role}", role, command)
        self.require_success(record)
        lines = (self.folder / record["stdout"]).read_text(encoding="ascii").splitlines()
        if len(lines) != 6 + len(sources):
            raise StudyError(f"{role}: unexpected SSH identity output")
        system, node, kernel, uid, connection, affinity, *digests = lines
        if system != "Linux" or not re.fullmatch(r"[1-9][0-9]*", uid) or not node or not kernel:
            raise StudyError(f"{role}: expected a Linux endpoint with a non-root SSH account")
        origin_ip, origin_port, local_ip, local_port = connection.split()
        allowed = [int(cpu) for cpu in affinity.split(",")]
        if not set(cpus) <= set(allowed):
            raise StudyError(f"{role}: requested CPUs {cpus} are outside Linux affinity {allowed}")
        hashes = {}
        for path, digest in zip(sources, digests):
            if not re.fullmatch(r"[0-9a-f]{64}  -", digest):
                raise StudyError(f"{role}: invalid source fingerprint for {path}")
            hashes[path] = digest.split()[0]
        self.execution["observed_endpoints"][role] = {
            "node": node, "system": system, "kernel": kernel, "uid": int(uid),
            "ssh_origin_ip": str(ipaddress.ip_address(origin_ip)), "ssh_origin_port": int(origin_port),
            "ssh_local_ip": str(ipaddress.ip_address(local_ip)), "ssh_local_port": int(local_port),
            "allowed_cpus": allowed, "source_sha256": hashes,
        }

    def prepare(self, role):
        run_dir = PurePosixPath(self.plan["endpoints"][role]["run_dir"])
        parent = shlex.join(["mkdir", "-p", "--", str(run_dir.parent)])
        create = shlex.join(["mkdir", "-m", "700", "--", str(run_dir)])
        self.require_success(self.command(f"prepare-{role}", role, f"umask 077 && {parent} && exec {create}"))

    def start_workload(self, role, redirect=""):
        command = "umask 077 && exec " + shlex.join(self.plan[f"{role}_argv"]) + redirect
        self.deadlines[role] = time.monotonic() + self.plan[f"{role}_timeout"] + CONTROL_TIMEOUT + CLIENT_KILL_GRACE
        self.start(role, role, command)

    def launch_workloads(self):
        self.identify("server", self.config["worker_cpus"])
        self.identify("client", [self.config["client_cpu"]])
        observed = self.execution["observed_endpoints"]
        server, client = observed["server"], observed["client"]
        if (server["node"].removesuffix(".").casefold() == client["node"].removesuffix(".").casefold()
                or server["ssh_local_ip"] == client["ssh_local_ip"]):
            self.execution["purpose"] = "development"
        self.prepare("server")
        self.prepare("client")
        log = self.plan["endpoints"]["server"]["run_dir"] + "/server.log"
        self.start_workload("server", f" > {shlex.quote(log)} 2>&1")
        marker = f"LISTENING {self.config['port']}"
        grep = shlex.join(["grep", "-F", "-x", "-m", "1", "--", marker, log])
        probe = shlex.join(watchdog(READY_TIMEOUT, "sh", "-c", f"until {grep} 2>/dev/null; do sleep 0.25; done"))
        ready = self.command("ready", "server", probe, READY_TIMEOUT)
        self.require_success(ready)
        if (self.folder / ready["stdout"]).read_bytes() != (marker + "\n").encode("ascii"):
            raise StudyError(f"readiness probe did not return exactly {marker!r}")
        if self.running["server"][0].poll() is not None:
            raise StudyError("peer exited before client launch")
        self.start_workload("client")

    def settle(self, *, cancel=False):
        # A peer exit normally closes TCP and releases the client, even if the
        # peer exits first. Reap both and record both statuses on failures.
        for name in reversed(list(self.running)):
            # Keep the SSH channel for a bounded workload so its exit can confirm
            # that its writer has closed. Ancillary commands can be cancelled.
            cancel_transport = cancel and name not in self.deadlines
            _, record = self.running[name]
            while name in self.running:
                remaining = self.deadlines.get(name, time.monotonic()) - time.monotonic()
                try:
                    self.finish(name, 2 if cancel_transport else remaining,
                                cancel=cancel_transport)
                except KeyboardInterrupt:
                    self.execution["errors"].append(f"interrupted while settling {name}")
            try:
                self.require_success(record)
            except StudyError as exc:
                self.execution["errors"].append(str(exc))
        # A lost SSH channel does not prove that the remote writer has exited.
        unconfirmed = [end for role, end in self.deadlines.items()
                       if self.execution[f"{role}_exit"] is None]
        while unconfirmed and (remaining := max(unconfirmed) - time.monotonic()) > 0:
            try:
                time.sleep(remaining)
            except KeyboardInterrupt:
                self.execution["errors"].append("interrupted while awaiting remote watchdog")

    def collect(self):
        for role, paths in ARTIFACTS.items():
            if role not in self.deadlines:
                continue
            remote = self.plan["endpoints"][role]["run_dir"]
            for name, source in paths:
                destination = self.folder / name
                partial = name + ".partial"
                staged = self.folder / partial
                fetch = f"fetch-{name.replace('/', '-')}"
                try:
                    destination.parent.mkdir(mode=0o700, exist_ok=True)
                    seconds = (self.plan["csv_retrieval_timeout"] if name == CLIENT_REQUESTS
                               else RETRIEVAL_TIMEOUT)
                    command = shlex.join(["cat", "--", f"{remote}/{source}"])
                    record = self.command(fetch, role, command, seconds, partial)
                    fingerprint = artifact_fingerprint(staged)
                    try:
                        self.require_success(record)
                    except StudyError:
                        if fingerprint["bytes"]:
                            self.execution["artifacts"][partial] = fingerprint
                        raise
                    staged.rename(destination)
                    self.execution["artifacts"][name] = fingerprint
                    record["stdout"] = name
                    if not fingerprint["bytes"]:
                        raise StudyError("artifact is empty")
                except KeyboardInterrupt:
                    self.execution["errors"].append(f"retrieving {name}: controller interrupted")
                    while fetch in self.running:
                        try:
                            self.finish(fetch, 2, cancel=True)
                        except KeyboardInterrupt:
                            continue
                    # A completed rename can precede the interrupt. An unfinished
                    # fetch retains its .partial name regardless of byte count.
                    retained = name if destination.exists() else partial
                    if (self.folder / retained).is_file():
                        self.execution["artifacts"][retained] = artifact_fingerprint(self.folder / retained)
                except (OSError, StudyError) as exc:
                    self.execution["errors"].append(f"retrieving {name}: {exc}")

    def execute(self):
        errors = self.execution["errors"]
        interrupted = False
        try:
            try:
                self.launch_workloads()
            except (OSError, ValueError, StudyError, KeyboardInterrupt) as exc:
                interrupted = isinstance(exc, KeyboardInterrupt)
                errors.append(str(exc) or "controller interrupted")
            try:
                self.settle(cancel=interrupted)
            except KeyboardInterrupt:
                errors.append("controller interrupted while waiting for workloads")
                self.settle(cancel=True)
            self.collect()
            if not errors:
                if self.execution["server_exit"] != 0 or self.execution["client_exit"] != 0:
                    raise StudyError("both workloads must have confirmed zero exits")
                validate_receipts(self.folder, self.config, self.plan["peer_timeout"])
                self.execution["complete"] = True
        except (Exception, KeyboardInterrupt) as exc:
            detail = str(exc)
            errors.append(f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__)
            try:
                self.settle(cancel=True)
            except (Exception, KeyboardInterrupt) as exc:
                errors.append(f"cleanup: {type(exc).__name__}: {exc}")
        finally:
            self.execution["finished_at"] = utc_now()
            # Publish the final record once, atomically and without replacing an existing file.
            pending = self.folder / ".execution.json.tmp"
            with pending.open("x", encoding="utf-8") as stream:
                json.dump(self.execution, stream, indent=2)
                stream.write("\n")
            pending.chmod(0o400)
            os.link(pending, self.folder / "execution.json")
            pending.unlink()
        if errors:
            raise StudyError(f"{errors[0]} (details in {self.folder / 'execution.json'})")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, metavar="FILE", required=True)
    parser.add_argument("--output", type=Path, metavar="NEWDIR", required=True)
    parser.add_argument("--dry-run", action="store_true", help="print the plan without creating files or using SSH")
    args = parser.parse_args(argv)
    try:
        config = read_object(args.config)
        plan = make_plan(config)
        if args.dry_run:
            print(json.dumps(plan, indent=2))
            return 0
        args.output.mkdir(mode=0o700)
        write_json(args.output / "config.json", config)
        write_json(args.output / "plan.json", plan)
        Control(args.output, config, plan).execute()
    except (OSError, ValueError, StudyError, KeyboardInterrupt) as exc:
        print(f"run_peer_control: {exc or 'controller interrupted'}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

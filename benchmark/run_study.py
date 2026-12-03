#!/usr/bin/env python3
"""Run the Junction echo study from a controller with OpenSSH and Python 3."""

import argparse
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import socket
import subprocess
import sys
import time


CONNECT_TIMEOUT = 8
CONTROL_TIMEOUT = 20
READY_TIMEOUT = 35
RETRIEVAL_TIMEOUT = 60
RETRIEVAL_RETRY_INTERVAL = 2
CLIENT_KILL_GRACE = 5
# Keep these bounds in sync with the guest, client generators and observer.
MAX_REGISTERED = 256
MAX_REQUESTS = 1_000_000
MAX_COMPILED_PHASE_REQUESTS = 4_000_000
MAX_COMPILED_REQUESTS = 5_000_000
MAX_RATE = 1_000_000_000
MAX_WATCHDOG_SECONDS = 3_600
UID_PLACEHOLDER = "DROP_PRIV_UID=<remote UID>"
CLIENT_SUMMARY = "client/summary.json"
CLIENT_REQUESTS = "client/requests.csv"
CLIENT_RESOURCE = "client-resource.txt"
SERVER_RECEIPT = "server/host.json"
SERVER_LOG = "server/server.log"
RECEIPTS = (CLIENT_SUMMARY, SERVER_RECEIPT)
ARTIFACTS = {
    "client": (CLIENT_SUMMARY, CLIENT_REQUESTS, CLIENT_RESOURCE),
    "server": (SERVER_LOG, SERVER_RECEIPT),
}


class StudyError(Exception):
    pass


def read_object(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise StudyError(f"{path}: expected a JSON object")
    return data


def integer(data, key, minimum=None, maximum=None):
    value = data.get(key)
    if (type(value) is not int or (minimum is not None and value < minimum)
            or (maximum is not None and value > maximum)):
        raise StudyError(f"invalid integer for {key}: {value!r}")
    return value


def choice(data, key, options):
    value = data.get(key)
    if value not in options:
        raise StudyError(f"invalid {key} {value!r}. Expected one of {', '.join(options)}")
    return value


def require_study_generator(data, generator, context):
    if "generator" in data and data["generator"] != generator:
        raise StudyError(f"{context} generator {data['generator']!r} must match study generator {generator!r}")


def component(data, key):
    value = data.get(key)
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}", value):
        raise StudyError(f"invalid path component for {key}: {value!r}")
    return value


def remote_path(data, key):
    value = data.get(key)
    if not isinstance(value, str) or not value.startswith("/") or any(ord(c) < 32 for c in value):
        raise StudyError(f"{key} must be an absolute remote path")
    path = PurePosixPath(value)
    if ".." in path.parts:
        raise StudyError(f"{key} must not contain '..'")
    return path


def endpoint(deployment, role):
    target = deployment.get(f"{role}_ssh")
    if not isinstance(target, str):
        raise StudyError(f"{role}_ssh must have the form user@host")
    user, separator, hostname = target.partition("@")
    host = hostname.removesuffix(".").lower()
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if (not separator or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", user)
            or len(host) > 253 or not all(re.fullmatch(label, part) for part in host.split("."))):
        raise StudyError(f"{role}_ssh must have the form user@host")
    # Parse legacy numeric IPv4 syntax locally, without resolving hostnames.
    try:
        host = socket.inet_ntoa(socket.inet_aton(host))
    except OSError:
        pass
    port_key = f"{role}_port"
    port = integer(deployment, port_key, 1, 65535) if port_key in deployment else 22
    return {"ssh": target, "port": port}, host


def make_plan(study, deployment):
    header = {
        "schema_version": integer(study, "schema_version", 1, 1),
        "purpose": choice(study, "purpose", ("development", "performance")),
        "backend": choice(study, "backend", ("tap", "dpdk")),
        "seed": integer(study, "seed"),
    }
    if "generator" in study:
        header["generator"] = choice(study, "generator", ("python", "c-poll-v1"))
    generator = header.get("generator", "python")
    require_study_generator(deployment, generator, "deployment")
    compiled = generator == "c-poll-v1"
    client_script = "fast_client.py" if compiled else "echo_client.py"
    request_limit = MAX_COMPILED_REQUESTS if compiled else MAX_REQUESTS
    if deployment.get("backend") != header["backend"]:
        raise StudyError("deployment backend must match study backend")
    server, server_host = endpoint(deployment, "server")
    client, client_host = endpoint(deployment, "client")
    if header["purpose"] == "performance":
        if header["backend"] != "dpdk" or server_host == client_host:
            raise StudyError("performance requires DPDK and distinct server and client hostnames")
    study_key = component(deployment, "study_key")
    server_root = remote_path(deployment, "server_root")
    client_root = remote_path(deployment, "client_root")
    config = remote_path(deployment, "server_config")
    guest_ip = deployment.get("guest_ip")
    if not isinstance(guest_ip, str):
        raise StudyError("guest_ip must be an IPv4 address string")
    guest_ip = str(ipaddress.IPv4Address(guest_ip))
    pid = integer(deployment, "iokernel_pid", 1)
    cpu = integer(deployment, "client_cpu", 0)
    base_port = integer(deployment, "base_port", 1, 65535)
    drain = deployment.get("drain_seconds")
    if type(drain) not in (int, float) or not 0 < drain <= 2**31 - 1:
        raise StudyError("drain_seconds must be a positive number in the supported range")
    cases = study.get("cases")
    if not isinstance(cases, list) or not cases:
        raise StudyError("cases must be a nonempty ordered list")
    if base_port + len(cases) - 1 > 65535:
        raise StudyError("the full case list exceeds the TCP port range")

    plan = []
    case_ids = set()
    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            raise StudyError(f"case {index + 1} must be a JSON object")
        case_id = component(case, "id")
        require_study_generator(case, generator, case_id)
        # Case-fold for the controller's case-insensitive macOS filesystems.
        if case_id.casefold() in case_ids:
            raise StudyError(f"duplicate case ID: {case_id}")
        case_ids.add(case_id.casefold())
        integer(case, "block", 1)
        variant = choice(case, "variant", ("direct", "wrapper", "native"))
        registered = integer(case, "registered", 1, MAX_REGISTERED)
        active = integer(case, "active", 1, registered)
        size = integer(case, "size", 1)
        if size not in (64, 4096):
            raise StudyError(f"{case_id}: size must be 64 or 4096")
        rate = integer(case, "rate", 1, MAX_RATE)
        warmup = integer(case, "warmup", 0)  # Protocol permits a zero-warmup barrier.
        count = integer(case, "count", 1)
        rows = warmup + count
        if compiled and max(warmup, count) > MAX_COMPILED_PHASE_REQUESTS:
            raise StudyError(f"{case_id}: each phase must be at most {MAX_COMPILED_PHASE_REQUESTS} requests")
        if rows > request_limit:
            raise StudyError(f"{case_id}: warmup and count together must be at most {request_limit}")
        port = base_port + index
        # Include time for connection setup, both phase drains and teardown.
        offered_seconds = (rows + rate - 1) // rate
        client_timeout = offered_seconds + math.ceil(4 * drain) + 30
        server_timeout = READY_TIMEOUT + client_timeout + 2 * CONTROL_TIMEOUT
        if server_timeout > MAX_WATCHDOG_SECONDS:
            raise StudyError(f"{case_id}: computed observer watchdog ({server_timeout}s) "
                             f"exceeds {MAX_WATCHDOG_SECONDS}s")
        if compiled:
            # The client can serialize rows after teardown, beyond the guest's traffic budget.
            client_timeout += math.ceil(rows / 20_000)

        server_dir = server_root / "runs" / study_key / "server" / case_id
        client_dir = client_root / "runs" / study_key / "client" / case_id
        tree = server_root / ("native" if variant == "native" else "baseline")
        matched = ["--port", str(port), "--registered", str(registered), "--size", str(size),
                   "--warmup", str(warmup), "--count", str(count)]
        server_argv = [
            "sudo", "-n", "env", UID_PLACEHOLDER, "python3",
            str(server_root / "bench/observe_server.py"), "--output", str(server_dir / "server"),
            "--network-pid", str(pid), "--network-exe", str(server_root / "baseline/lib/caladan/iokerneld"),
            "--timeout", str(server_timeout), "--", str(tree / "build/junction/junction_run"),
            str(config), f"--interpreter_path={tree / 'install/bin/ld.so'}",
            f"--glibc_path={tree / 'install/lib'}/",
            "--", str(server_root / "bench/echo-server"), "--bind", guest_ip,
            *matched, "--mode", variant,
        ]
        client_argv = [
            "/usr/bin/time", "-v", "-o", str(client_dir / CLIENT_RESOURCE),
            "taskset", "-c", str(cpu), "python3", str(client_root / "bench" / client_script),
            "--host", guest_ip, *matched, "--active", str(active), "--rate", str(rate),
            "--drain-seconds", str(drain), "--output", str(client_dir / "client"),
        ]
        trial = {
            "id": case_id, "study": header, "study_key": study_key, "port": port,
            "endpoints": {
                "server": dict(server, run_dir=str(server_dir)),
                "client": dict(client, run_dir=str(client_dir)),
            },
            "server_timeout": server_timeout, "client_timeout": client_timeout,
            "server_argv": server_argv, "client_argv": client_argv,
        }
        if compiled:
            trial["client_csv_retrieval_timeout"] = RETRIEVAL_TIMEOUT + math.ceil(rows / 12_000)
        plan.append((case, trial))
    return plan


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def read_receipt(path):
    receipt = read_object(path)
    if type(receipt.get("complete")) is not bool:
        raise StudyError(f"{path} requires a boolean complete field")
    return receipt


def artifact_fingerprint(path):
    if path.is_symlink() or not path.is_file():
        raise StudyError(f"{path} must be a regular artifact file")
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as artifact:
        for chunk in iter(lambda: artifact.read(1024 * 1024), b""):
            size += len(chunk)
            digest.update(chunk)
    return {"bytes": size, "sha256": digest.hexdigest()}


def can_resume(folder, case, plan):
    if not folder.is_dir() or folder.is_symlink():
        return False
    try:
        execution = read_object(folder / "execution.json")
        saved_artifacts = execution.get("artifacts")
        if (read_object(folder / "case.json") != case or execution.get("plan") != plan
                or execution.get("complete") is not True or execution.get("errors") != []
                or any(type(execution.get(key)) is not int or execution[key] != 0
                       for key in ("server_exit", "client_exit"))
                or not isinstance(saved_artifacts, dict)):
            return False
        artifacts = {name: artifact_fingerprint(folder / name)
                     for names in ARTIFACTS.values() for name in names}
        return saved_artifacts == artifacts and all(item["bytes"] > 0 for item in artifacts.values())
    except (OSError, ValueError, StudyError):
        return False


def ssh_argv(endpoint, remote_command):
    # Ignore routing/forwarding overrides. Use the Mac's default keys or agent
    # and its existing known-hosts entries with the supplied address and port.
    return [
        "ssh", "-F", "/dev/null", "-T", "-a", "-x",
        "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no",
        "-o", f"ConnectTimeout={CONNECT_TIMEOUT}", "-o", "ConnectionAttempts=1",
        "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2",
        "-p", str(endpoint["port"]), "--", endpoint["ssh"], remote_command,
    ]


class Trial:
    def __init__(self, folder, plan):
        self.folder = folder
        self.plan = plan
        self.children = {}
        self.prepared = set()
        self.workload_deadlines = {}
        self.execution = {
            "schema_version": 1, "plan": plan, "started_at": utc_now(), "finished_at": None,
            "node_names": {},
            "server_argv": None, "server_exit": None,
            "client_argv": None, "client_exit": None,
            "complete": False, "errors": [], "commands": [], "artifacts": {},
        }

    def save(self):
        pending = self.folder / ".execution.json.tmp"
        write_json(pending, self.execution)
        pending.replace(self.folder / "execution.json")

    def start(self, name, role, command, stdout=None):
        argv = ssh_argv(self.plan["endpoints"][role], command)
        stdout = stdout or f"ssh-{name}.stdout.log"
        stderr = f"ssh-{name}.stderr.log"
        record = {
            "name": name, "role": role, "ssh_argv": argv, "stdout": stdout, "stderr": stderr,
            "started_at": utc_now(), "finished_at": None, "returncode": None, "error": None,
        }
        self.execution["commands"].append(record)
        self.save()
        try:
            with (self.folder / stdout).open("xb") as out, (self.folder / stderr).open("xb") as err:
                process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out,
                                           stderr=err, start_new_session=True)
        except OSError as exc:
            record.update(error=str(exc), finished_at=utc_now())
            self.save()
            raise StudyError(f"{name}: {exc}") from exc
        self.children[name] = process, record
        return process

    def finish(self, name, timeout, cancel=False):
        process, record = self.children[name]
        if cancel and process.poll() is None:
            record["error"] = "controller cancelled the SSH child"
            process.terminate()
        try:
            returncode = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            if not record["error"]:
                record["error"] = f"SSH command exceeded its {timeout:g}s controller deadline"
            process.kill()
            try:
                returncode = process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                returncode = process.poll()
        del self.children[name]
        record.update(returncode=returncode, finished_at=utc_now())
        if record["error"] is None:
            if returncode == 255:
                record["error"] = "SSH exited 255 with no confirmed remote exit status"
            elif returncode is None or returncode < 0:
                record["error"] = f"SSH child did not exit normally (status {returncode})"
        if name in ("server", "client") and record["error"] is None:
            self.execution[f"{name}_exit"] = returncode
        self.save()
        return record

    def command(self, name, role, command, timeout=CONTROL_TIMEOUT, stdout=None):
        self.start(name, role, command, stdout)
        return self.finish(name, timeout)

    @staticmethod
    def require_success(record):
        if record["error"] or record["returncode"] != 0:
            error = record["error"] or f"SSH exited {record['returncode']}"
            raise StudyError(f"{record['name']}: {error} (see {record['stderr']})")

    def verify_performance_nodes(self):
        node_names = self.execution["node_names"]
        for role in ("server", "client"):
            result = self.command(f"node-name-{role}", role, "uname -n")
            self.require_success(result)
            node = (self.folder / result["stdout"]).read_text(encoding="ascii").strip()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", node):
                raise StudyError(f"{role} SSH account did not report a valid OS node name")
            node_names[role] = node
            self.save()
        server, client = (node_names[role].removesuffix(".").lower() for role in ("server", "client"))
        if server == client:
            raise StudyError(f"performance requires distinct OS node names (both reported {server!r})")

    def prepare(self, role):
        path = PurePosixPath(self.plan["endpoints"][role]["run_dir"])
        parent = shlex.join(["mkdir", "-p", "--", str(path.parent)])
        create = shlex.join(["mkdir", "-m", "700", "--", str(path)])
        result = self.command(f"prepare-{role}", role, f"umask 077; {parent} && exec {create}")
        self.require_success(result)
        self.prepared.add(role)

    def wait_for_listener(self, server):
        marker = f"LISTENING {self.plan['port']}"
        log = self.plan["endpoints"]["server"]["run_dir"] + "/" + SERVER_LOG
        probe = shlex.join(["sudo", "-n", "grep", "-F", "-x", "-m", "1", "--", marker, log])
        deadline = time.monotonic() + READY_TIMEOUT
        attempt = 0
        while time.monotonic() < deadline:
            if server.poll() is not None:
                self.require_success(self.finish("server", 0))
                raise StudyError("server exited before client launch")
            attempt += 1
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            result = self.command(f"ready-{attempt}", "server", probe, min(remaining, CONTROL_TIMEOUT))
            if result["error"] or result["returncode"] not in (0, 1, 2):
                self.require_success(result)
            if result["returncode"] == 0:
                output = (self.folder / result["stdout"]).read_bytes().splitlines()
                if marker.encode("ascii") not in output:
                    raise StudyError(f"readiness command did not return {marker!r}")
                if server.poll() is None:
                    return
            # grep reports 1 while the marker is absent, and 2 until the log exists.
            time.sleep(min(0.25, max(0, deadline - time.monotonic())))
        raise StudyError(f"server did not report {marker!r} within {READY_TIMEOUT}s")

    def run_workload(self):
        if self.plan["study"]["purpose"] == "performance":
            self.verify_performance_nodes()
        self.prepare("server")
        self.prepare("client")
        uid_result = self.command("server-uid", "server", "id -u")
        self.require_success(uid_result)
        uid = (self.folder / uid_result["stdout"]).read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[1-9][0-9]{0,9}", uid):
            raise StudyError("server SSH account did not report a non-root numeric UID")

        server_argv = list(self.plan["server_argv"])
        server_argv[server_argv.index(UID_PLACEHOLDER)] = f"DROP_PRIV_UID={uid}"
        self.execution["server_argv"] = server_argv
        server = self.start("server", "server", "exec " + shlex.join(server_argv))
        self.workload_deadlines["server"] = time.monotonic() + self.plan["server_timeout"] + CONTROL_TIMEOUT
        self.wait_for_listener(server)

        client_timeout = self.plan["client_timeout"]
        # Fix the GNU time report's locale so its final line can confirm the report is complete.
        client_argv = ["timeout", f"--kill-after={CLIENT_KILL_GRACE}s", f"{client_timeout}s",
                       "env", "LC_ALL=C",
                       *self.plan["client_argv"]]
        self.execution["client_argv"] = client_argv
        self.workload_deadlines["client"] = time.monotonic() + client_timeout + CONTROL_TIMEOUT + CLIENT_KILL_GRACE
        self.start("client", "client", "exec " + shlex.join(client_argv))
        while self.children:
            for name, (process, _) in list(self.children.items()):
                if process.poll() is not None:
                    self.require_success(self.finish(name, 0))
                elif time.monotonic() >= self.workload_deadlines[name]:
                    raise StudyError(f"{name} exceeded its controller deadline")
            if self.children:
                time.sleep(0.1)

    def fetch_artifact(self, role, index, name, retry_until, *, promote=True):
        destination = self.folder / name
        destination.parent.mkdir(mode=0o700, exist_ok=True)
        remote_dir = self.plan["endpoints"][role]["run_dir"]
        # Only the observer's known result files need privilege.
        privilege = ["sudo", "-n"] if role == "server" else []
        command = shlex.join([*privilege, "cat", "--", f"{remote_dir}/{name}"])
        exited = self.execution[f"{role}_exit"] is not None
        file_timeout = RETRIEVAL_TIMEOUT
        if name == CLIENT_REQUESTS:
            file_timeout = self.plan.get("client_csv_retrieval_timeout", RETRIEVAL_TIMEOUT)
        attempt = 0
        while True:
            attempt += 1
            remaining = 0 if retry_until is None else retry_until - time.monotonic()
            # Allow a final bounded transfer after the watchdog has expired.
            timeout = min(file_timeout, remaining) if remaining > 0 else file_timeout
            suffix = "" if attempt == 1 else f"-retry-{attempt}"
            partial = name + suffix + ".partial"
            staged = self.folder / partial
            try:
                result = self.command(f"fetch-{role}-{index}{suffix}", role, command, timeout, partial)
                self.require_success(result)
                if not exited and staged.stat().st_size == 0:
                    raise StudyError(f"empty artifact: {name}")
                if not exited and name in RECEIPTS:
                    # A successful cat may have read a receipt still being written.
                    read_receipt(staged)
                if name == CLIENT_RESOURCE:
                    # The client's summary can precede GNU time writing and closing the report.
                    if not re.search(rb"(?:^|\n)\tExit status: [0-9]+\n\Z", staged.read_bytes()):
                        raise StudyError("GNU time report is missing its final exit-status line")
            except (OSError, ValueError, StudyError):
                if remaining <= 0:
                    raise
                time.sleep(min(RETRIEVAL_RETRY_INTERVAL, max(0, retry_until - time.monotonic())))
                continue
            if promote:
                fingerprint = artifact_fingerprint(staged)
                staged.rename(destination)
                self.execution["artifacts"][name] = fingerprint
                result["stdout"] = name
                self.save()
                if fingerprint["bytes"] == 0:
                    raise StudyError(f"empty artifact: {name}")
            return

    def collect(self):
        for role, paths in ARTIFACTS.items():
            if role not in self.prepared:
                continue
            exited = self.execution[f"{role}_exit"] is not None
            retry_until = None if exited else self.workload_deadlines.get(role)
            artifacts = list(enumerate(paths, 1))
            server_log_closed = False
            if role == "server" and not exited:
                # Wait for the final observer receipt before saving its log.
                artifacts.reverse()
            for index, name in artifacts:
                try:
                    # The observer receipt and client summary can establish closure without SSH status.
                    promote = (exited or name in RECEIPTS or name == CLIENT_RESOURCE
                               or (name == SERVER_LOG and server_log_closed)
                               or (name == CLIENT_REQUESTS and CLIENT_SUMMARY in self.execution["artifacts"]))
                    self.fetch_artifact(role, index, name, retry_until, promote=promote)
                    if name in RECEIPTS:
                        receipt = read_receipt(self.folder / name)
                        if name == SERVER_RECEIPT:
                            server_log_closed = receipt.get("log_complete") is True
                        if not receipt["complete"]:
                            raise StudyError(f"{name} reports complete=false")
                except (OSError, ValueError, StudyError) as exc:
                    self.execution["errors"].append(f"retrieving {name}: {exc}")

    def execute(self):
        errors = self.execution["errors"]
        interrupted = False
        workload_complete = False
        try:
            self.run_workload()
            workload_complete = True
        except (OSError, ValueError, StudyError, KeyboardInterrupt) as exc:
            interrupted = isinstance(exc, KeyboardInterrupt)
            errors.append(str(exc) or "controller interrupted")
        finally:
            try:
                # Let outstanding remote watchdogs finalize their receipts
                # before we retrieve them, within the original wall bounds.
                for name in list(self.children):
                    deadline = self.workload_deadlines.get(name, time.monotonic())
                    remaining = deadline - time.monotonic()
                    if interrupted or remaining <= 0:
                        self.finish(name, 2, cancel=True)
                    else:
                        self.finish(name, remaining)
                self.collect()
            except KeyboardInterrupt:
                errors.append("controller interrupted during cleanup")
                for name in list(self.children):
                    self.finish(name, 2, cancel=True)
            self.execution.update(complete=workload_complete and not errors, finished_at=utc_now())
            self.save()
        if errors:
            raise StudyError(f"{self.plan['id']}: {errors[0]} (details in {self.folder / 'execution.json'})")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("study", type=Path, metavar="STUDY", help="directory containing study.json")
    parser.add_argument("--deployment", required=True, type=Path, metavar="FILE")
    parser.add_argument("--dry-run", action="store_true", help="print logical commands without running SSH")
    parser.add_argument("--only", action="append", metavar="CASE_ID", help="select a case (repeatable)")
    parser.add_argument("--resume", action="store_true", help="skip matching, complete cases")
    args = parser.parse_args()

    try:
        plan = make_plan(read_object(args.study / "study.json"), read_object(args.deployment))
        if args.only:
            selected = set(args.only)
            missing = selected - {case["id"] for case, _ in plan}
            if missing:
                raise StudyError(f"unknown case IDs: {', '.join(sorted(missing))}")
            plan = [item for item in plan if item[0]["id"] in selected]
        if args.dry_run:
            print(json.dumps([{key: trial[key] for key in ("id", "server_argv", "client_argv")}
                              for _, trial in plan], indent=2))
            return 0

        runs = args.study / "runs"
        if runs.is_symlink():
            raise StudyError(f"runs directory is a symlink: {runs}")
        pending = []
        for case, trial in plan:
            folder = runs / case["id"]
            if not os.path.lexists(folder):
                pending.append((case, trial, folder))
            elif args.resume:
                if not can_resume(folder, case, trial):
                    raise StudyError(f"Cannot verify a matching complete trial at {folder}. "
                                     "Select a fresh case with --only")
                print(f"Skipping complete case {case['id']}", file=sys.stderr)
            else:
                raise StudyError(f"existing trial directory {folder}. Select a fresh case with --only")
        for case, trial, folder in pending:
            runs.mkdir(mode=0o700, exist_ok=True)
            folder.mkdir(mode=0o700)
            write_json(folder / "case.json", case)
            runner = Trial(folder, trial)
            runner.save()
            runner.execute()
            print(f"Completed {case['id']} in {folder}", file=sys.stderr)
        return 0
    except (OSError, ValueError, StudyError, KeyboardInterrupt) as exc:
        print(f"run_study: {exc or 'controller interrupted'}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

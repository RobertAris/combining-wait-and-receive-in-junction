"""Reconstruct the two pinned patches and check the staged receive contract.

With --linux, build the pinned archive and exercise local TCP on Linux x86-64.
The Linux checks require a kernel with epoll_pwait2, a C toolchain and libevent.
Pass --archive if memcached-1.6.24.tar.gz is outside the inputs directory.
"""

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import socket
import subprocess
import tarfile
import tempfile
import time


HERE = Path(__file__).resolve().parent
INPUTS = HERE.parents[1] / "artifacts/extension-2026-12-02/memcached-waitrecv/inputs"
RELEASE = "memcached-1.6.24"
ARCHIVE_SHA = "f905ec0b38432a8a80bccd04e90e74d5ecba98b8f647e5d61e4bb54085a7a422"
PRODUCTION = HERE / "memcached-waitrecv.patch"
PRODUCTION_SHA = "1d3a94dc415d4f499ae95851f8c07bb1613b53c06d2b6bcdee1ae4228be2d71a"
OVERLAY = HERE / "staged-epoll-control.patch"
MANIFEST_SHA = "30d240674046774acee910c1f1e40db8223196cf6ae866f4557d6ae58cbb11d6"
SWITCH = "MEMCACHED_JUNCTION_WAIT_RECV"
BACKEND = SWITCH + "_BACKEND"
TRACE = SWITCH + "_TRACE"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_files(tree, hashes):
    for name, digest in hashes.items():
        require(sha256(tree / name) == digest, f"Pinned input mismatch: {tree / name}")


def apply_patches(tree):
    for patch, whitespace in ((PRODUCTION, "nowarn"), (OVERLAY, "error-all")):
        subprocess.run(["git", "apply", f"--whitespace={whitespace}", str(patch)],
                       cwd=tree, check=True)
        if patch == PRODUCTION:
            production_source = (tree / "memcached.c").read_text()
    return production_source


def function(source, name):
    definition = re.search(rf"^[a-zA-Z_][\w *]+\b{name}\([^;{{]*\{{\n.*?^\}}",
                           source, re.MULTILINE | re.DOTALL)
    require(definition is not None, f"Missing C definition: {name}")
    return definition.group()


def inspect_overlay(tree, production_source):
    source = (tree / "memcached.c").read_text()
    for name in ("drive_machine", "transmit", "junction_recv_read", "junction_recv_drive",
                 "junction_recv_detach", "junction_recv_connected", "junction_recv_update_event"):
        require(function(source, name) == function(production_source, name),
                f"Shared data/control path changed: {name}")

    for name, tokens in {
        "junction_recv_arm": ("EPOLL_CTL_ADD", "EPOLLIN | EPOLLRDHUP", ".data.u64 = stage->cookie"),
        "junction_recv_suspend": ("EPOLL_CTL_DEL", "stage->registered = false"),
        "junction_recv_resolve": ("conns[fd]", "c->thread != me", "c->junction_recv->cookie != cookie"),
        "junction_recv_epoll_wait": ("syscall(SYS_epoll_pwait2", "JUNCTION_WAIT_RECV_MAX_RESULTS",
                                     "&remaining", "sizeof(stage->bytes)", "MSG_DONTWAIT",
                                     "error == EAGAIN", "deadline - now"),
        "junction_recv_batch": ("junction_recv_epoll_wait", "junction_wait_recv(",
                                "stage->terminal_pending = true", "junction_recv_drive(batch[i], EV_READ)"),
        "junction_recv_worker_loop": ("worker->ready_count ? 0 : JUNCTION_RECV_TIMEOUT_US",),
        "junction_recv_worker_report": ('worker->epoll ? "epoll" : JUNCTION_RECV_BACKEND',),
    }.items():
        body = function(source, name)
        for token in tokens:
            require(token in body, f"Missing receive contract in {name}: {token}")

    arm = function(source, "junction_recv_arm")
    wait = function(source, "junction_recv_epoll_wait")
    require("EPOLLET" not in arm and "EPOLLONESHOT" not in arm, "Expected level triggering")
    require(len(re.findall(r"\brecv\(", wait)) == 1 and
            not re.search(r"\b(?:ppoll|poll|epoll_wait|epoll_pwait)\(", wait),
            "Expected only epoll_pwait2 and one recv per event")
    require("#define JUNCTION_RECV_BYTES 16384\n#define JUNCTION_RECV_TIMEOUT_US 50\n" in source,
            "The staged byte or wait budget changed")
    require("JUNCTION_WAIT_RECV_MAX_RESULTS = 8," in (tree / "junction_wait_recv.h").read_text(),
            "The result cap changed")


def check_sparse(directory, manifest):
    tree = directory / "sparse"
    tree.mkdir()
    upstream = INPUTS / "upstream"
    verify_files(upstream, manifest)
    for name in manifest:
        shutil.copyfile(upstream / name, tree / name)
    production_source = apply_patches(tree)
    inspect_overlay(tree, production_source)
    print(f"Verified {len(manifest)} pinned files and reconstructed both patches. "
          f"Portable staged receive contract checks passed. Overlay SHA-256 {sha256(OVERLAY)}.",
          flush=True)


def config_environment(enabled=None, backend=None, trace=None):
    env = os.environ.copy()
    for key, value in ((SWITCH, enabled), (BACKEND, backend), (TRACE, trace)):
        env.pop(key, None)
        if value is not None:
            env[key] = value
    return env


def server_args(binary, port, threads=1):
    return [str(binary), "-u", "nobody", "-l", "127.0.0.1", "-p", str(port), "-U", "0",
            "-c", "2048", "-m", "64", "-t", str(threads), "-B", "ascii", "-W", "-X"]


def check_rejected_configs(binary):
    for enabled, backend, trace, threads, diagnostic in (
        (None, "epoll", None, 1, f"{BACKEND} requires {SWITCH}=1"),
        ("0", "native", None, 1, f"{BACKEND} requires {SWITCH}=1"),
        ("1", "", None, 1, f"{BACKEND} must be native or epoll"),
        ("1", "other", None, 1, f"{BACKEND} must be native or epoll"),
        ("other", "epoll", None, 1, f"{SWITCH} must be 0 or 1"),
        ("0", None, "1", 1, f"{TRACE} requires {SWITCH}=1"),
        ("1", "epoll", None, 2, f"{SWITCH} requires -t 1"),
    ):
        result = subprocess.run(server_args(binary, 0, threads),
                                env=config_environment(enabled, backend, trace),
                                capture_output=True, text=True, timeout=10)
        require(result.returncode == 64 and diagnostic in result.stderr,
                f"Expected EX_USAGE with {diagnostic!r}, got {result.returncode}: {result.stderr}")


def check_wake_and_eof(port):
    request = b"set staged 0 0 2\r\nok\r\nget staged\r\nget staged\r\n"
    reply = b"STORED\r\n" + b"VALUE staged 0 2\r\nok\r\nEND\r\n" * 2
    peers = set()
    for _ in range(12):
        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            peers.add(str(client.getsockname()[1]))
            time.sleep(0.01)  # Let the registered socket become idle before sending.
            client.sendall(request)
            client.shutdown(socket.SHUT_WR)
            with client.makefile("rb") as stream:
                require(stream.read(len(reply) + 1) == reply,
                        "Incorrect pipelined response or bytes after the expected half-close")
    return peers, len(request)


def check_report(log, backend, peers, request_size):
    stats_prefix = "junction_wait_recv stats "
    stats = [line for line in log.splitlines() if line.startswith(stats_prefix)]
    if backend is None:
        require(not stats, "Ordinary libevent unexpectedly used the staged worker")
        return
    require(len(stats) == 1, f"Expected one worker report, found {len(stats)}")
    fields = dict(word.split("=", 1) for word in stats[0][len(stats_prefix):].split())
    require(fields["backend"] == backend and int(fields["timeouts"]) > 0,
            f"Incorrect backend or no idle timeout: {stats[0]}")

    trace_prefix = "junction_wait_recv trace "
    eof_cookies = set()
    batches = Counter()
    for line in log.splitlines():
        if not line.startswith(trace_prefix):
            continue
        record = dict(word.split("=", 1) for word in line[len(trace_prefix):].split())
        size = int(record["result"])
        require(size <= 16384, f"A receive exceeded the byte cap: {line}")
        batches[record["wait"]] += 1
        if record["peer_port"] in peers and size == 0:
            require(int(record["stream_end"]) == request_size,
                    f"EOF preceded complete request bytes: {line}")
            cookie = int(record["cookie"])
            require(cookie not in eof_cookies, f"Duplicate terminal record: {line}")
            eof_cookies.add(cookie)
    require(batches and max(batches.values()) <= 8, "Missing trace or a batch exceeded eight results")
    require(len(eof_cookies) >= 12, "Missing terminal records after the explicit half-closes")
    fds = {cookie & 0xffffffff for cookie in eof_cookies}
    require(len(fds) < len(eof_cookies), "The functional run did not observe server fd reuse")


def run_service(binary, enabled, policy, backend, full_suite):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    env = config_environment(enabled, policy, "4096" if backend else None)
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(server_args(binary, port), env=env,
                                   stdout=output, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 10
            while process.poll() is None and time.monotonic() < deadline:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.03)
            else:
                raise RuntimeError("Memcached failed to start")

            peers, request_size = check_wake_and_eof(port)
            if full_suite:
                from service_checks import exercise
                exercise("127.0.0.1", port)
            process.send_signal(signal.SIGUSR1)
            require(process.wait(timeout=15) == 0, "Graceful shutdown failed")
            output.seek(0)
            check_report(output.read().decode(), backend, peers, request_size)
        except Exception:
            output.seek(0)
            print(output.read(8000).decode(errors="replace"), flush=True)
            raise
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
    print(f"Linux functional checks passed for switch={enabled!r}, policy={policy!r}, "
          f"observed backend={backend or 'libevent'}, ELF SHA-256 {sha256(binary)}.", flush=True)


def check_linux(directory, archive, manifest):
    require(sha256(archive) == ARCHIVE_SHA, f"Pinned archive mismatch: {archive}")
    for flavor in ("production", "shim"):
        build = directory / flavor
        build.mkdir()
        # Only the SHA-verified release archive is extracted.
        with tarfile.open(archive) as tar:
            tar.extractall(build)
        tree = build / RELEASE
        verify_files(tree, manifest)
        apply_patches(tree)
        env = os.environ.copy()
        env["CPPFLAGS"] = "-DMEMCACHED_JUNCTION_WAIT_RECV_TEST" if flavor == "shim" else ""
        subprocess.run(["./configure"], cwd=tree, env=env, check=True, timeout=180)
        subprocess.run(["make", "-j2", "memcached"], cwd=tree, env=env, check=True, timeout=240)
        binary = tree / "memcached"
        if flavor == "production":
            check_rejected_configs(binary)
            run_service(binary, "0", None, None, full_suite=True)
            run_service(binary, "1", "epoll", "epoll", full_suite=True)
        else:
            run_service(binary, "1", None, "linux-test", full_suite=False)
            run_service(binary, "1", "native", "linux-test", full_suite=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--linux", action="store_true", help="also build and run Linux functional checks")
    parser.add_argument("--archive", type=Path, default=INPUTS / f"{RELEASE}.tar.gz")
    args = parser.parse_args()
    if args.linux and (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        parser.error("--linux requires Linux x86-64")
    manifest = INPUTS / "upstream-files.json"
    require(sha256(manifest) == MANIFEST_SHA, "Pinned sparse source manifest changed")
    require(sha256(PRODUCTION) == PRODUCTION_SHA, "Pinned production patch changed")
    hashes = json.loads(manifest.read_text())
    with tempfile.TemporaryDirectory(prefix="staged-epoll-check-") as tmp:
        directory = Path(tmp)
        check_sparse(directory, hashes)
        if args.linux:
            check_linux(directory, args.archive, hashes)


if __name__ == "__main__":
    main()

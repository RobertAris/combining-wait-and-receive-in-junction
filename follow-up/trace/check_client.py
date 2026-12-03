#!/usr/bin/env python3
"""Build the derived client and check it with synthetic files and a loopback peer."""

from contextlib import ExitStack
import csv
import errno
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time


HERE = Path(__file__).resolve().parent
BASE = HERE.parent / "burst" / "mc_coordinated.c"
GENERATOR = HERE / "make_client.py"
CATALOG_HEADER = b"id\tkey\tbytes\n"
SCHEDULE_HEADER = ("ordinal", "cycle", "arm", "position", "conn", "offset_ns", "key")
RESULT_HEADER = SCHEDULE_HEADER + ("intended_ns", "release_ns", "write_ns", "completion_ns", "status")
CATALOG = [("Z", 1), ("a8Bc19", 73), ("Q" * 249 + "9", 2048), ("AlphaBetaGamma12", 311)]
CATALOG += [(f"Unused{i:03d}", 3) for i in range(4, 70)]
CATALOG += [("B7long", 19)]
ROWS = (
    (0, 44, "A", -1, 0, 0, 0),
    (1, 44, "B", 0, 1, 0, 1),
    (2, 44, "B", 1, 0, 1_000_000, 1),
    (3, 45, "C", 2, 0, 2_000_000, 2),
    (4, 45, "A", 5, 1, 2_000_000, 0),
    (5, 45, "C", 8, 1, 3_000_000, 3),
    (6, 46, "B", 4, 0, 4_000_000, 3),
    (7, 46, "A", -1, 0, 5_000_000, 70),
)
DRAIN_NS = 5_000_000_000


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def run(args, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, timeout=15, **kwargs)


def rejected(result, diagnostic):
    require(result.returncode == 1 and diagnostic in result.stderr,
            f"expected {diagnostic!r}, got exit {result.returncode}: {result.stderr}")


def build(root):
    generated = root / "trace.c"
    executable = root / "trace-client"
    command = [sys.executable, GENERATOR, BASE, generated]
    result = run(command)
    require(result.returncode == 0, result.stderr)
    original = generated.read_bytes()
    result = run(command)
    require(result.returncode == 1 and generated.read_bytes() == original,
            "generator accepted an existing output")

    changed = root / "changed.c"
    changed.write_bytes(BASE.read_bytes() + b"\n")
    absent = root / "absent.c"
    rejected(run([sys.executable, GENERATOR, changed, absent]), "SHA-256")
    source_link = root / "base-link.c"
    source_link.symlink_to(BASE)
    result = run([sys.executable, GENERATOR, source_link, absent])
    require(result.returncode == 1, "generator accepted a symlink source")
    source_fifo = root / "base-fifo.c"
    os.mkfifo(source_fifo)
    rejected(run([sys.executable, GENERATOR, source_fifo, absent]), "regular file")
    require(not absent.exists(), "failed generation produced a file")

    output_link = root / "output-link.c"
    output_link.symlink_to(absent)
    result = run([sys.executable, GENERATOR, BASE, output_link])
    require(result.returncode == 1 and output_link.is_symlink() and not absent.exists(),
            "generator accepted an output symlink")

    result = run(["cc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", generated, "-o", executable])
    require(result.returncode == 0, result.stderr)
    return executable


def write_schedule(path, rows):
    lines = [SCHEDULE_HEADER, *rows]
    path.write_text("".join("\t".join(map(str, row)) + "\n" for row in lines), encoding="ascii")


def client_env(catalog, epoch):
    env = os.environ.copy()
    for name, value in (("MC_CATALOG", catalog), ("MC_COMMON_EPOCH_NS", epoch)):
        if value is None:
            env.pop(name, None)
        else:
            env[name] = str(value)
    return env


def reject_catalog(executable, schedule, output, catalog, diagnostic="MC_CATALOG"):
    result = run([executable, "127.0.0.1", "1", schedule, output], env=client_env(catalog, None))
    rejected(result, diagnostic)
    require(not output.exists(), "invalid input produced a measurement CSV")


def check_catalogs(root, executable, catalog):
    schedule = root / "validation.tsv"
    output = root / "rejected.csv"
    write_schedule(schedule, ROWS[:1])
    for path in (None, "", root / "absent.tsv", root):
        reject_catalog(executable, schedule, output, path)
    catalog_link = root / "catalog-link.tsv"
    catalog_link.symlink_to(catalog)
    reject_catalog(executable, schedule, output, catalog_link)
    fifo = root / "catalog-fifo.tsv"
    os.mkfifo(fifo)
    reject_catalog(executable, schedule, output, fifo)

    invalid = root / "invalid.tsv"
    invalid.write_bytes(b"id,key,bytes\n0\tA\t1\n")
    reject_catalog(executable, schedule, output, invalid, "invalid header")
    for data in (
        b"", b"1\tA\t1\n", b"0\tA\t1\n2\tB\t1\n", b"0\tA\t1\n0\tB\t1\n",
        b"0\tA\t1\n1\tB\t1\n2\tA\t2\n", b"+0\tA\t1\n", b"0\t\t1\n",
        b"0\tKey_1\t1\n", b"0\tA\x00B\t1\n", b"0\tA\xffB\t1\n", b"0\t" + b"X" * 251 + b"\t1\n",
        b"0\tA\t0\n", b"0\tA\t2049\n", b"0\tA\t18446744073709551616\n", b"0\tA\t1\t2\n",
        b"0\tA\t1 \n", b"0\t" + b"X" * 100_000 + b"\t1\n",
    ):
        invalid.write_bytes(CATALOG_HEADER + data)
        reject_catalog(executable, schedule, output, invalid)

    # 100,000 short objects fit. An out-of-range schedule key must fail after loading them.
    write_schedule(schedule, ((0, 44, "A", -1, 0, 0, 100_000),))
    with invalid.open("wb") as file:
        file.write(CATALOG_HEADER)
        for i in range(100_000):
            file.write(f"{i}\tK{i:06d}\t1\n".encode("ascii"))
    reject_catalog(executable, schedule, output, invalid, "invalid row")
    with invalid.open("ab") as file:
        file.write(b"100000\tK100000\t1\n")
    reject_catalog(executable, schedule, output, invalid, "too many entries")

    with invalid.open("wb") as file:
        file.write(CATALOG_HEADER)
        for i in range(81_000):
            file.write(f"{i}\tK{i:06d}\t2048\n".encode("ascii"))
    reject_catalog(executable, schedule, output, invalid, "wire memory limit exceeded")


def now_ns():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC)


def loopback_available():
    operation = "socket"
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener, \
             socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connector:
            connector.settimeout(2)
            listener.settimeout(2)
            for operation, action in (
                ("bind", lambda: listener.bind(("127.0.0.1", 0))),
                ("listen", listener.listen),
                ("connect", lambda: connector.connect(listener.getsockname())),
            ):
                action()
            operation = "accept"
            with listener.accept()[0]:
                return True
    except OSError as error:
        if error.errno not in (errno.EPERM, errno.EACCES):
            raise
        print(f"SKIP IPv4 loopback {operation} (127.0.0.1): {error}. "
              "Lead must verify the TCP fixture in a permitted environment.")
        return False


def expected_reply(key_id):
    key, size = CATALOG[key_id]
    payload = bytes(33 + (key_id * 17 + j * 13) % 90 for j in range(size))
    return f"VALUE {key} 0 {size}\r\n".encode("ascii") + payload + b"\r\nEND\r\n"


def reply_batches(conn, replies, mode):
    if conn == 0 and mode == "payload":
        long_reply = bytearray(replies[2])
        last_payload = -len(b"\r\nEND\r\n") - 1
        long_reply[last_payload] ^= 1
        return (replies[0] + replies[1], bytes(long_reply))
    if conn == 1 and mode == "reorder":
        return (replies[1] + replies[0],)
    if conn == 1 and mode == "drain":
        # Keep the stream open with the final frame one byte short until the deadline.
        return (b"".join(replies)[:-1],)
    if conn == 0:
        long_reply = replies[2]
        return (replies[0] + replies[1] + long_reply[:9], long_reply[9:-3],
                long_reply[-3:] + b"".join(replies[3:]))
    return (b"".join(replies),)


def check_rows(path, mode, epoch, deadline):
    with path.open(encoding="ascii", newline="") as file:
        header, *rows = csv.reader(file)
    require(header == list(RESULT_HEADER), f"incorrect CSV header: {header}")
    require(len(rows) == len(ROWS), f"{mode}: expected {len(ROWS)} raw rows, got {len(rows)}")
    for expected, row in zip(ROWS, rows):
        require(len(row) == len(header) and row[:7] == list(map(str, expected)),
                f"{mode}: changed schedule identity: {row}")
        ordinal, _, _, _, conn, offset, _ = expected
        intended, release, written, completed = map(int, row[7:11])
        status = "ok"
        if mode in ("missing-epoch", "past-epoch"):
            status = "common_epoch_missed_or_invalid"
            require((intended, release, written, completed) == (0, 0, 0, 0),
                    f"{mode}: unexpected timestamps: {row}")
        else:
            require(intended == epoch + offset, f"{mode}: changed common origin: {row}")
            require(intended <= release <= written < deadline, f"{mode}: invalid write clocks: {row}")
            if (mode == "payload" and conn == 0 and ordinal >= 3) or (mode == "reorder" and conn == 1):
                status = "protocol_error"
            if mode == "drain" and ordinal == 5:
                status = "timeout"
            if status == "ok":
                require(written <= completed < deadline, f"{mode}: invalid completion clock: {row}")
            else:
                require(completed == 0, f"{mode}: unverified row has completion timestamp: {row}")
        require(row[11] == status, f"{mode}: expected {status}: {row}")


def check_tcp(root, executable, schedule, catalog, mode):
    output = root / f"{mode}.csv"
    expired = mode in ("missing-epoch", "past-epoch")
    with ExitStack() as resources:
        listener = resources.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
        listener.bind(("127.0.0.1", 0))
        listener.listen(2)
        listener.settimeout(8)
        epoch = now_ns() - 1 if expired else now_ns() + 750_000_000
        deadline = epoch + ROWS[-1][5] + DRAIN_NS
        args = [executable, "127.0.0.1", str(listener.getsockname()[1]), schedule, output]
        env = client_env(catalog, None if mode == "missing-epoch" else epoch)
        with subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) as client:
            try:
                peers = []
                for _ in range(2):
                    sock = resources.enter_context(listener.accept()[0])
                    sock.settimeout(8)
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    peers.append((sock, resources.enter_context(sock.makefile("rb"))))
                if not expired:
                    batches = []
                    for conn, (_, reader) in enumerate(peers):
                        replies = []
                        for ordinal, _, _, _, stream, offset, key_id in ROWS:
                            if stream != conn:
                                continue
                            expected = f"get {CATALOG[key_id][0]}\r\n".encode("ascii")
                            actual = reader.readline(len(expected) + 1)
                            require(actual == expected, f"{mode}: wrong GET for row {ordinal}: {actual!r}")
                            require(now_ns() >= epoch + offset, f"{mode}: GET sent before intended time")
                            replies.append(expected_reply(key_id))
                        batches.append(reply_batches(conn, replies, mode))
                    for (sock, _), chunks in zip(peers, batches):
                        for i, chunk in enumerate(chunks):
                            if i:
                                time.sleep(0.02)
                            sock.sendall(chunk)
                stdout, stderr = client.communicate(timeout=8)
                finished = now_ns()
                require(client.returncode == (0 if mode == "success" else 1),
                        f"{mode}: exit {client.returncode}\n{stdout}{stderr}")
                if mode == "drain":
                    require(finished >= deadline, "client exited before the hard drain deadline")
                for _, reader in peers:
                    try:
                        extra = reader.read(1)
                    except ConnectionResetError:
                        require(mode in ("payload", "reorder"), f"{mode}: unexpected TCP reset")
                    else:
                        require(extra == b"", f"{mode}: unexpected trailing client command")
            finally:
                if client.poll() is None:
                    client.kill()
                    client.communicate()
    check_rows(output, mode, epoch, deadline)


def main():
    with tempfile.TemporaryDirectory(prefix="mc-trace-check-") as temporary:
        root = Path(temporary)
        executable = build(root)
        print("PASS pinned generation, exclusive publication and strict C11 build")
        catalog = root / "catalog.tsv"
        with catalog.open("wb") as file:
            file.write(CATALOG_HEADER)
            for i, (key, size) in enumerate(CATALOG):
                file.write(f"{i}\t{key}\t{size}\n".encode("ascii"))
        check_catalogs(root, executable, catalog)
        print("PASS catalog and schedule input validation")
        if loopback_available():
            schedule = root / "schedule.tsv"
            write_schedule(schedule, ROWS)
            for mode in ("success", "payload", "reorder", "drain", "missing-epoch", "past-epoch"):
                check_tcp(root, executable, schedule, catalog, mode)
                print(f"PASS IPv4 loopback {mode}")


if __name__ == "__main__":
    main()

"""Build mc_probe and exercise its ASCII protocol over loopback TCP."""

import csv
import os
from contextlib import ExitStack
from pathlib import Path
import socket
import subprocess
import tempfile
import time


SOURCE = Path(__file__).with_name("mc_probe.c")
INPUT = "ordinal cycle arm position conn offset_ns key".split()
TIMES = "intended_ns release_ns write_ns completion_ns".split()
OUTPUT = INPUT + TIMES + ["status"]
CC = ["cc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror"]
SEND_SHIM = """
#include <errno.h>
#include <sys/socket.h>

ssize_t probe_send(int fd, const void *data, size_t size, int flags)
{
    static int retry;
    if (retry) {
        retry = 0;
        errno = EAGAIN;
        return -1;
    }
    retry = 1;
    return send(fd, data, size > 3 ? 3 : size, flags);
}
"""


def stamp():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC)


def tcp_fixture_available():
    if os.getenv("MC_CHECK_FORCE_SOCKETPAIR") == "1":
        return False
    return True


TCP_FIXTURE = tcp_fixture_available()
PAIR_SHIM = r"""
#include <arpa/inet.h>
#include <errno.h>
#include <netinet/tcp.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <unistd.h>

/* A connected stream fixture when the test runner cannot bind IP sockets. */
int fixture_socket(int family, int type, int protocol)
{
    static unsigned used;
    (void)family;
    (void)type;
    (void)protocol;
    const char *fd = getenv(used++ ? "MC_PAIR_SECOND" : "MC_PAIR_FIRST");
    if (!fd) return socket(AF_UNIX, SOCK_STREAM, 0);
    int original = atoi(fd);
    int copy = dup(original);
    close(original);
    return copy;
}
int fixture_connect(int fd, const struct sockaddr *peer, socklen_t length)
{
    (void)fd;
    (void)peer;
    (void)length;
    if (getenv("MC_PAIR_FIRST")) return 0;
    errno = ECONNREFUSED;
    return -1;
}
int fixture_setsockopt(int fd, int level, int option, const void *value, socklen_t length)
{
    if (level == IPPROTO_TCP && option == TCP_NODELAY) return 0;
    return setsockopt(fd, level, option, value, length);
}
"""


def build(root):
    binary = root / "mc_probe"
    flags = [] if TCP_FIXTURE else ["-Dsocket=fixture_socket", "-Dconnect=fixture_connect",
                                         "-Dsetsockopt=fixture_setsockopt"]
    helpers = []
    if not TCP_FIXTURE:
        pair_shim = root / "pair_shim.c"
        pair_shim.write_text(PAIR_SHIM, encoding="ascii")
        helpers.append(str(pair_shim))
    short = root / "mc_probe_short_send"
    send_shim = root / "send_shim.c"
    send_shim.write_text(SEND_SHIM, encoding="ascii")
    for dest in (binary, short):
        obj = root / (dest.name + ".o")
        symbols = flags + (["-Dsend=probe_send"] if dest == short else [])
        subprocess.run([*CC, *symbols, "-c", str(SOURCE), "-o", str(obj)], check=True)
        support = helpers + ([str(send_shim)] if dest == short else [])
        subprocess.run([*CC, str(obj), *support, "-o", str(dest)], check=True)
    return binary, short


def schedule(*rows):
    return [(i, *row) for i, row in enumerate(rows)]


def tsv(rows):
    return "\t".join(INPUT) + "\n" + "".join(
        "\t".join(map(str, row)) + "\n" for row in rows
    )


def get(key):
    return f"get k{key:02d}\r\n".encode("ascii")


def payload(key):
    return bytes([ord("A") + key % 26]) * 64


def reply(key):
    return f"VALUE k{key:02d} 0 64\r\n".encode("ascii") + payload(key) + b"\r\nEND\r\n"


class Stream:
    def __init__(self, sock):
        sock.settimeout(2)
        if sock.family == socket.AF_INET:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock = sock
        self.pending = bytearray()

    def expect(self, data):
        while len(self.pending) < len(data):
            chunk = self.sock.recv(4096)
            assert chunk, f"EOF while expecting {data!r}, got {self.pending!r}"
            self.pending.extend(chunk)
        found = bytes(self.pending[:len(data)])
        assert found == data, (found, data)
        del self.pending[:len(data)]
        return stamp()

    def send(self, data):
        self.sock.sendall(data)

    def expect_disconnect(self):
        assert not self.pending, self.pending
        try:
            assert self.sock.recv(4096) == b""
        except ConnectionResetError:
            pass


def expect_set(stream, key):
    command = f"set k{key:02d} 0 0 64\r\n".encode("ascii")
    stream.expect(command + payload(key) + b"\r\n")


def prime(stream):
    for key in range(64):
        expect_set(stream, key)
        if key == 0:
            stream.send(b"ST")
            time.sleep(0.01)
            stream.send(b"ORED\r\n")
            continue
        before_ack = stamp()
        stream.send(b"STORED\r\n")
    return before_ack


def read_results(output, planned):
    with output.open(newline="", encoding="ascii") as f:
        reader = csv.DictReader(f)
        assert reader.fieldnames == OUTPUT, reader.fieldnames
        rows = list(reader)
    assert len(rows) == len(planned), (rows, planned)
    for row, expected in zip(rows, planned):
        assert list(row) == OUTPUT and all(value is not None for value in row.values()), row
        for field in INPUT + TIMES:
            if field != "arm":
                row[field] = int(row[field])
        assert tuple(row[field] for field in INPUT) == expected, (row, expected)
        intended, released, written, completed = (row[field] for field in TIMES)
        if released:
            assert 0 < intended <= released, row
        if written:
            assert 0 < released <= written, row
        if completed:
            assert 0 < written <= completed and row["status"] == "ok", row
        else:
            assert row["status"] and row["status"] != "ok", row

    if rows[0]["intended_ns"]:
        t0 = rows[0]["intended_ns"] - rows[0]["offset_ns"]
        assert t0 > 0
        assert all(row["intended_ns"] == t0 + row["offset_ns"] for row in rows), rows
    else:
        assert all(not any(row[field] for field in TIMES) for row in rows), rows
    return rows


def command(binary, listener, path, output):
    return [str(binary), "127.0.0.1", str(listener.getsockname()[1] if listener else 1), str(path), str(output)]


def exchange(binary, root, name, planned, fixture, success):
    path, output = root / f"{name}.tsv", root / f"{name}.csv"
    path.write_text(tsv(planned), encoding="ascii")
    with ExitStack() as stack:
        listener = None
        inherited = {}
        passed = ()
        if TCP_FIXTURE:
            listener = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            listener.bind(("127.0.0.1", 0))
            listener.listen(2)
            listener.settimeout(2)
        else:
            pairs = [socket.socketpair() for _ in range(2)]
            for pair in pairs:
                for endpoint in pair:
                    stack.enter_context(endpoint)
            passed = tuple(pair[0].fileno() for pair in pairs)
            inherited = dict(MC_PAIR_FIRST=str(passed[0]), MC_PAIR_SECOND=str(passed[1]))
        client = subprocess.Popen(command(binary, listener, path, output),
                                  env={**os.environ, **inherited}, pass_fds=passed,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            if TCP_FIXTURE:
                streams = [Stream(stack.enter_context(listener.accept()[0])) for _ in range(2)]
            else:
                for app, _ in pairs:
                    app.close()
                streams = [Stream(peer) for _, peer in pairs]
            witnesses = fixture(streams, output)
            stdout, stderr = client.communicate(timeout=8)
            stopped = stamp()
            assert not stdout, stdout
            assert (client.returncode == 0) == success, (name, client.returncode, stderr)
            assert client.returncode >= 0, (name, client.returncode, stderr)
        finally:
            if client.poll() is None:
                client.kill()
            client.communicate(timeout=2)
    return read_results(output, planned), witnesses, stopped


def check_pipeline(binary, root, name):
    planned = schedule(
        (7, "A", -1, 1, 0, 0),
        (7, "A", 1, 0, 1_000_000, 1),
        (7, "A", 2, 0, 2_000_000, 63),
        (8, "B", -1, 0, 2_000_000, 11),
        (8, "B", 8, 1, 4_000_000, 21),
        (9, "C", -1, 1, 5_000_000, 3),
        (9, "C", 0, 1, 6_000_000, 5),
    )

    def fixture(streams, output):
        first, second = streams
        primed = prime(first)
        # Read every GET, including later GETs on both streams, before replying.
        observed = [streams[conn].expect(get(key)) for _, _, _, _, conn, _, key in planned]
        assert output.read_bytes() == b""
        first.send(reply(1)[:19])
        second.send(reply(0)[:2])
        time.sleep(0.015)
        first_tail = stamp()
        first.send(reply(1)[19:] + reply(63) + reply(11)[:-3])
        second_tail = stamp()
        second.send(reply(0)[2:] + reply(21) + reply(3) + reply(5))
        time.sleep(0.015)
        last = stamp()
        first.send(reply(11)[-3:])
        return primed, observed, [second_tail, first_tail, first_tail, last,
                                 second_tail, second_tail, second_tail]

    rows, (primed, observed, tails), stopped = exchange(binary, root, name, planned, fixture, True)
    for row, seen, tail in zip(rows, observed, tails):
        assert primed <= row["intended_ns"] <= row["release_ns"] <= seen, row
        assert row["write_ns"] <= row["completion_ns"], row
        assert tail <= row["completion_ns"] <= stopped, row
    print(f"PASS {name}")


def check_stream_failure(binary, root, name, corrupt, status):
    planned = schedule(
        (0, "C", -1, 0, 0, 1),
        (0, "C", 1, 0, 500_000, 2),
        (0, "C", 2, 0, 1_000_000, 3),
        (1, "B", -1, 1, 1_000_000, 4),
        (0, "C", 3, 0, 400_000_000, 5),
        (1, "B", 1, 1, 400_000_000, 6),
    )

    def fixture(streams, output):
        first, second = streams
        prime(first)
        for _, _, _, _, conn, _, key in planned[:4]:
            streams[conn].expect(get(key))
        first.send(reply(1) + corrupt)
        if status == "peer_closed":
            first.sock.shutdown(socket.SHUT_WR)
        first.expect_disconnect()
        second.send(reply(4))
        second.expect(get(6))
        assert output.read_bytes() == b""
        second.send(reply(6))

    rows, _, _ = exchange(binary, root, name, planned, fixture, False)
    assert [row["status"] for row in rows] == ["ok", status, status, "ok", status, "ok"], rows
    assert all(row["write_ns"] for row in rows[:4]), rows
    assert rows[4]["intended_ns"] and not rows[4]["release_ns"] and not rows[4]["write_ns"], rows
    print(f"PASS {name}")


def check_timeout(binary, root):
    planned = schedule((0, "A", -1, 0, 0, 0), (0, "A", 1, 1, 2_000_000, 1))

    def fixture(streams, output):
        first, second = streams
        prime(first)
        first.expect(get(0))
        second.expect(get(1))
        first.send(reply(0)[:-1])
        second.send(reply(1))

    rows, _, stopped = exchange(binary, root, "drain_timeout", planned, fixture, False)
    assert [row["status"] for row in rows] == ["timeout", "ok"], rows
    assert rows[0]["write_ns"] and not rows[0]["completion_ns"], rows
    assert 5_000_000_000 <= stopped - rows[-1]["intended_ns"] < 7_000_000_000, rows
    print("PASS drain_timeout")


def check_setup_failure(binary, root, name, ack, status):
    planned = schedule((0, "A", -1, 0, 0, 0), (0, "A", 1, 1, 2_000_000, 1))

    def fixture(streams, output):
        start = stamp()
        expect_set(streams[0], 0)
        assert output.read_bytes() == b""
        streams[0].send(ack)
        return start

    rows, start, stopped = exchange(binary, root, name, planned, fixture, False)
    assert all(row["status"] == status and not any(row[field] for field in TIMES)
               for row in rows), rows
    if status == "setup_timeout":
        assert 4_500_000_000 <= stopped - start < 7_000_000_000
    print(f"PASS {name}")


def check_input(binary, root):
    path, output = root / "input.tsv", root / "input.csv"
    planned = schedule((0, "A", -1, 1, 12, 0), (0, "A", 1, 0, 20, 1))
    valid = tsv(planned)
    invalid = {
        "header": valid.replace("offset_ns", "offset"),
        "embedded NUL": valid.replace("\t12\t0", "\t12\t0\0"),
        "empty": "\t".join(INPUT) + "\n",
        "ordinal": valid.replace("\n1\t", "\n2\t"),
        "cycle": valid.replace("\n1\t0\t", "\n1\t-1\t"),
        "offset order": valid.replace("\t20\t", "\t11\t"),
        "arm": valid.replace("\tA\t", "\tD\t"),
        "position": valid.replace("\t-1\t", "\t9\t"),
        "conn": valid.replace("\t1\t12", "\t2\t12"),
        "key": valid.replace("\t20\t1", "\t20\t64"),
        "extra field": valid.replace("\t20\t1", "\t20\t1\t0"),
        "overflow": valid.replace("\t20\t", "\t18446744073709551616\t"),
        "timeline overflow": valid.replace("\t20\t", "\t18446744073709551615\t"),
    }
    argv = [str(binary), "127.0.0.1", "1", str(path), str(output)]
    for name, schedule_text in invalid.items():
        path.write_text(schedule_text, encoding="ascii")
        result = subprocess.run(argv, capture_output=True, timeout=2)
        assert result.returncode > 0 and not output.exists(), (name, result)

    path.write_text(valid, encoding="ascii")
    output.write_bytes(b"existing artifact\n")
    result = subprocess.run(argv, capture_output=True, timeout=2)
    assert result.returncode > 0 and output.read_bytes() == b"existing artifact\n", result
    print("PASS invalid schedules and exclusive output")


def check_connect_failure(binary, root):
    path, output = root / "refused.tsv", root / "refused.csv"
    planned = schedule((0, "A", -1, 1, 12, 0), (0, "A", 1, 0, 20, 1))
    path.write_text(tsv(planned), encoding="ascii")
    # A bound socket without listen() produces a local connection refusal.
    if TCP_FIXTURE:
        # Hold the target port with a live outbound connection. It cannot be
        # claimed by a competing listener and a new inbound SYN gets ECONNREFUSED.
        # Darwin can instead silently drop SYNs for a bound-but-unconnected socket.
        with socket.socket() as listener, socket.socket() as occupied:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            occupied.connect(listener.getsockname())
            with listener.accept()[0]:
                result = subprocess.run(command(binary, occupied, path, output),
                                        capture_output=True, timeout=7)
    else:
        result = subprocess.run(command(binary, None, path, output), capture_output=True, timeout=2)
    assert result.returncode > 0, result
    rows = read_results(output, planned)
    assert all(row["status"] == "setup_connect_error" and not any(row[field] for field in TIMES)
               for row in rows), rows
    print("PASS connect refusal")


def main():
    print("Transport:", "real IPv4 TCP" if TCP_FIXTURE else "inherited local socketpairs")
    with tempfile.TemporaryDirectory(prefix="mc-probe-") as tmp:
        root = Path(tmp)
        binary, short = build(root)
        check_input(binary, root)
        check_connect_failure(binary, root)
        check_pipeline(binary, root, "pipeline_fragment_and_coalesce")
        check_pipeline(short, root, "pipeline_short_write_and_eagain")
        check_stream_failure(binary, root, "wrong_key", reply(28), "protocol_error")
        check_stream_failure(binary, root, "wrong_payload",
                             reply(2).replace(payload(2), b"X" * 64), "protocol_error")
        check_stream_failure(binary, root, "bad_end", reply(2)[:-5] + b"BAD\r\n", "protocol_error")
        check_stream_failure(binary, root, "partial_reply_then_eof", reply(2)[:-1], "peer_closed")
        check_setup_failure(binary, root, "setup_wrong_ack", b"STORED\r\njunk",
                            "setup_protocol_error")
        check_setup_failure(binary, root, "setup_timeout", b"ST", "setup_timeout")
        check_timeout(binary, root)


if __name__ == "__main__":
    main()

"""Compile and check the derived RESP2 clients with local stream fixtures."""

import errno
import os
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path


HERE = Path(__file__).resolve().parent
BURST = HERE.parent / "burst"

# Share the baseline fixture's socketpair shim, stream I/O and CSV clock checks.
sys.dont_write_bytecode = True
sys.path.insert(0, str(BURST))
from check_mc_probe import CC, PAIR_SHIM, TIMES, Stream, read_results, schedule, stamp, tsv


GOLDEN_GET = b"*2\r\n$3\r\nGET\r\n$3\r\nk00\r\n"
GOLDEN_VALUE = b"00" + b"A" * 62
GOLDEN_SET = b"*3\r\n$3\r\nSET\r\n$3\r\nk00\r\n$64\r\n" + GOLDEN_VALUE + b"\r\n"


def generate(source, output, error=None):
    result = subprocess.run(
        [sys.executable, HERE / "make_client.py", source, output],
        capture_output=True, timeout=10,
    )
    assert result.returncode == (1 if error else 0), result
    assert not result.stdout, result
    if error:
        assert error in result.stderr, result
    else:
        assert not result.stderr, result


def build(root, tcp):
    shim = root / "pair_shim.c"
    if not tcp:
        shim.write_text(PAIR_SHIM, encoding="ascii")

    binaries = []
    for name in ("probe", "coordinated"):
        baseline = BURST / f"mc_{name}.c"
        source = root / f"redis_{name}.c"
        binary = source.with_suffix("")
        generate(baseline, source)
        first = source.read_bytes()
        generate(baseline, source)
        assert source.read_bytes() == first, name
        subprocess.run([*CC, source, "-o", binary], check=True, timeout=30)
        if not tcp:
            obj = source.with_suffix(".o")
            symbols = ["-Dsocket=fixture_socket", "-Dconnect=fixture_connect",
                       "-Dsetsockopt=fixture_setsockopt"]
            subprocess.run([*CC, *symbols, "-c", source, "-o", obj], check=True, timeout=30)
            binary = binary.with_name(binary.name + "_pair")
            subprocess.run([*CC, obj, shim, "-o", binary], check=True, timeout=30)
        binaries.append(binary)

    frozen = root / "copied_baseline.c"
    frozen.write_bytes((BURST / "mc_probe.c").read_bytes())
    generate(BURST / "mc_coordinated.c", frozen, b"output would overwrite")
    assert frozen.read_bytes() == (BURST / "mc_probe.c").read_bytes()
    frozen.write_bytes(frozen.read_bytes() + b"\n")
    rejected = root / "rejected.c"
    generate(frozen, rejected, b"unrecognized Memcached baseline")
    assert not rejected.exists()
    print("PASS frozen-source guard, deterministic generation and -Werror builds")
    return binaries


def use_tcp_fixture():
    if os.getenv("MC_CHECK_FORCE_SOCKETPAIR") == "1":
        print("Transport: inherited local socketpairs (MC_CHECK_FORCE_SOCKETPAIR=1)", flush=True)
        return False
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(2)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.settimeout(2)
                probe.connect(listener.getsockname())
                with listener.accept()[0]:
                    pass
    except OSError as error:
        if error.errno not in (errno.EACCES, errno.EPERM, errno.EAFNOSUPPORT,
                               errno.EPROTONOSUPPORT, errno.EADDRNOTAVAIL):
            raise
        print(f"Transport: inherited local socketpairs (IPv4 unavailable: {error})", flush=True)
        return False
    print("Transport: real IPv4 loopback TCP", flush=True)
    return True


def exchange(binary, root, tcp, name, planned, fixture, *, stderr_expected=b"", epoch=None):
    path, output = root / f"{name}.tsv", root / f"{name}.csv"
    path.write_text(tsv(planned), encoding="ascii")
    env = os.environ.copy()
    env.pop("MC_COMMON_EPOCH_NS", None)
    if epoch is not None:
        env["MC_COMMON_EPOCH_NS"] = str(epoch)

    with ExitStack() as stack:
        port, passed = 1, ()
        if tcp:
            listener = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            listener.bind(("127.0.0.1", 0))
            listener.listen(2)
            listener.settimeout(2)
            port = listener.getsockname()[1]
        else:
            pairs = [socket.socketpair() for _ in range(2)]
            for pair in pairs:
                for endpoint in pair:
                    stack.enter_context(endpoint)
            passed = tuple(app.fileno() for app, _ in pairs)
            env.update(MC_PAIR_FIRST=str(passed[0]), MC_PAIR_SECOND=str(passed[1]))

        client = subprocess.Popen(
            [binary, "127.0.0.1", str(port), path, output], env=env, pass_fds=passed,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            if tcp:
                streams = [Stream(stack.enter_context(listener.accept()[0])) for _ in range(2)]
            else:
                for app, _ in pairs:
                    app.close()
                streams = [Stream(peer) for _, peer in pairs]
            witnesses = fixture(streams, output)
            stdout, stderr = client.communicate(timeout=8)
            stopped = stamp()
            assert client.returncode == int(bool(stderr_expected)), (name, client.returncode, stderr)
            assert not stdout and stderr == stderr_expected, (name, stdout, stderr)
        finally:
            if client.poll() is None:
                client.kill()
            client.communicate(timeout=2)
    return read_results(output, planned), witnesses, stopped


def get(key):
    return GOLDEN_GET if key == 0 else b"*2\r\n$3\r\nGET\r\n$3\r\nk%02d\r\n" % key


def value(key):
    return b"%02d" % key + bytes([ord("A") + key % 26]) * 62


def reply(key):
    return b"$64\r\n" + value(key) + b"\r\n"


def prime(stream):
    stream.expect(GOLDEN_SET)
    stream.send(b"+O")
    time.sleep(0.01)
    stream.send(b"K\r\n")
    for key in range(1, 64):
        stream.expect(b"*3\r\n$3\r\nSET\r\n$3\r\nk%02d\r\n$64\r\n" % key + value(key) + b"\r\n")
        before_ack = stamp()
        stream.send(b"+OK\r\n")
    return before_ack


def check_pipeline(binary, root, tcp, name, epoch=None):
    planned = schedule(
        (7, "A", -1, 1, 0, 0),
        (7, "A", 1, 0, 1_000_000, 1),
        (7, "A", 2, 0, 2_000_000, 63),
        (8, "B", -1, 0, 2_000_000, 11),
        (8, "B", 8, 1, 4_000_000, 21),
        (9, "C", -1, 1, 5_000_000, 3),
    )

    def fixture(streams, output):
        first, second = streams
        primed = prime(first)
        observed = [streams[conn].expect(get(key)) for _, _, _, _, conn, _, key in planned]
        assert output.read_bytes() == b""
        first.send(reply(1)[:19])
        second.send(reply(0)[:2])
        time.sleep(0.015)
        first_tail = stamp()
        first.send(reply(1)[19:] + reply(63) + reply(11)[:-1])
        second_tail = stamp()
        second.send(reply(0)[2:] + reply(21) + reply(3))
        time.sleep(0.015)
        last = stamp()
        first.send(reply(11)[-1:])
        first.expect_disconnect()
        second.expect_disconnect()
        return primed, observed, [second_tail, first_tail, first_tail, last, second_tail, second_tail]

    rows, (primed, observed, tails), stopped = exchange(
        binary, root, tcp, name, planned, fixture, epoch=epoch,
    )
    for row, seen, tail in zip(rows, observed, tails):
        assert primed <= row["intended_ns"] <= row["release_ns"] <= seen, row
        assert tail <= row["completion_ns"] <= stopped, row
        if epoch is not None:
            assert row["intended_ns"] == epoch + row["offset_ns"], row
    print(f"PASS {name}")


def check_stream_failure(binary, root, tcp, name, corrupt, status="protocol_error"):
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
        second.expect_disconnect()

    rows, _, _ = exchange(
        binary, root, tcp, name, planned, fixture, stderr_expected=f"connection 0: {status}\n".encode(),
    )
    assert [row["status"] for row in rows] == ["ok", status, status, "ok", status, "ok"], rows
    assert all(row["write_ns"] for row in rows[:4]), rows
    assert rows[4]["intended_ns"] and not rows[4]["release_ns"] and not rows[4]["write_ns"], rows
    print(f"PASS {name}")


def check_drain(binary, root, tcp):
    planned = schedule((0, "A", -1, 0, 0, 0), (0, "A", 1, 1, 2_000_000, 1))

    def fixture(streams, _):
        first, second = streams
        prime(first)
        first.expect(GOLDEN_GET)
        second.expect(get(1))
        first.send(reply(0)[:-1])
        second.send(reply(1))

    rows, _, stopped = exchange(binary, root, tcp, "drain_timeout", planned, fixture,
                                stderr_expected=b"timeout\n")
    assert [row["status"] for row in rows] == ["timeout", "ok"], rows
    assert rows[0]["write_ns"] and not rows[0]["completion_ns"], rows
    assert 5_000_000_000 <= stopped - rows[-1]["intended_ns"] < 7_000_000_000, rows
    print("PASS finite drain timeout with an incomplete RESP frame")


def check_before_schedule(binary, root, tcp, status, *, epoch=None):
    planned = schedule((0, "A", -1, 0, 0, 0), (0, "A", 1, 1, 2_000_000, 1))

    def fixture(streams, _):
        first, second = streams
        if epoch is None:
            first.expect(GOLDEN_SET)
            first.send(b"+OK\rX")
        else:
            prime(first)
        first.expect_disconnect()
        second.expect_disconnect()

    rows, _, _ = exchange(binary, root, tcp, status, planned, fixture,
                          stderr_expected=f"{status}\n".encode(), epoch=epoch)
    assert all(row["status"] == status and not any(row[field] for field in TIMES) for row in rows), rows
    print(f"PASS {status}")


def main():
    if not __debug__:
        raise SystemExit("Redis fixture requires Python assertions")
    assert value(0) == GOLDEN_VALUE and len({value(key) for key in range(64)}) == 64
    tcp = use_tcp_fixture()
    with tempfile.TemporaryDirectory(prefix="redis-client-") as tmp:
        root = Path(tmp)
        probe, coordinated = build(root, tcp)
        check_pipeline(probe, root, tcp, "pipeline_fragment_and_coalesce")
        check_pipeline(coordinated, root, tcp, "coordinated_absolute_clock",
                       epoch=stamp() + 1_000_000_000)
        check_before_schedule(coordinated, root, tcp, "common_epoch_missed_or_invalid",
                              epoch=stamp() - 1)
        check_before_schedule(probe, root, tcp, "setup_protocol_error")
        check_stream_failure(probe, root, tcp, "wrong_key", reply(28))
        check_stream_failure(probe, root, tcp, "wrong_value", reply(2)[:-3] + b"X\r\n")
        check_stream_failure(probe, root, tcp, "wrong_bulk_length", b"$63\r\n" + reply(2)[5:])
        check_stream_failure(probe, root, tcp, "bad_terminator", reply(2)[:-1] + b"X")
        check_stream_failure(probe, root, tcp, "partial_reply_then_eof", reply(2)[:-1], "peer_closed")
        check_drain(probe, root, tcp)


if __name__ == "__main__":
    main()

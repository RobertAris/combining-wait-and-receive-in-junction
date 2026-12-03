#!/usr/bin/env python3
"""Compile and exercise the actual sharded engine using only local socketpairs."""

import argparse
from contextlib import ExitStack
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

import build_engine
import client


HERE = Path(__file__).resolve().parent
BENCH = HERE.parent.parent / "benchmark"
ROW = struct.Struct("<QQQII")
NS = 1_000_000_000
OK, TIMEOUT, CORRUPT = 1, 3, 4


def _read_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        block = sock.recv(size - len(data))
        if not block:
            break
        data.extend(block)
    return bytes(data)


class SocketpairEcho:
    def __init__(self, args, peers, corrupt_id=None, bad_k=None):
        self.args = args
        self.peers = peers
        self.corrupt_id = corrupt_id
        self.bad_k = bad_k
        self.ids = [[] for _ in range(args.registered)]
        self.qs = []
        self.errors = []
        self.threads = []

    def _echo(self, peer, connection):
        args = self.args
        expected = []
        if connection < args.active:
            expected.extend(range(connection, args.warmup, args.active))
            if self.corrupt_id is None or self.corrupt_id >= args.warmup:
                expected.extend(args.warmup + i for i in range(connection, args.count, args.active))
        try:
            for request_id in expected:
                frame = _read_exact(peer, args.size)
                want = request_id.to_bytes(8, "big") + bytes([request_id & 255]) * (args.size - 8)
                assert frame == want, (connection, request_id, frame[:8], len(frame))
                self.ids[connection].append(request_id)
                if request_id == self.corrupt_id:
                    frame = frame[:-1] + bytes([frame[-1] ^ 1])
                peer.sendall(frame[:3])
                time.sleep(0.001)
                peer.sendall(frame[3:])
                if request_id == self.corrupt_id:
                    assert peer.recv(1) == b"", "traffic continued on corrupted stream"
                    return

            token = peer.recv(1)
            if self.corrupt_id is not None:
                assert token == b"", "Q sent after failed drain"
                return
            assert token == b"Q", (connection, token)
            self.qs.append(connection)
            peer.sendall(b"X" if connection == self.bad_k else b"K")
            peer.shutdown(socket.SHUT_WR)
        except Exception as exc:
            self.errors.append((connection, repr(exc)))

    def connect(self, host, port, registered, deadline, stack):
        assert registered == self.args.registered
        assert (host, port) == (self.args.host, self.args.port)
        clients = []
        servers = []
        for _ in range(registered):
            driver, peer = socket.socketpair()
            clients.append(stack.enter_context(driver))
            servers.append(self.peers.enter_context(peer))
            driver.settimeout(3)
            peer.settimeout(3)
            driver.sendall(b"H")
        assert all(_read_exact(peer, 1) == b"H" for peer in servers)
        servers[0].sendall(b"R")
        for connection, peer in enumerate(servers):
            thread = threading.Thread(target=self._echo, args=(peer, connection), daemon=True)
            thread.start()
            self.threads.append(thread)
        return clients

    def check(self):
        deadline = time.monotonic() + 3
        for thread in self.threads:
            thread.join(max(0, deadline - time.monotonic()))
        assert not any(thread.is_alive() for thread in self.threads), "mock peers failed to stop"
        assert not self.errors, self.errors
        if self.corrupt_id is None:
            assert sorted(self.qs) == list(range(self.args.registered)), self.qs


def _args(tmp, library, name, **overrides):
    params = dict(host="127.0.0.1", port=1, registered=6, active=4, size=4096,
                  rate=91, warmup=6, count=10, shards=2, cpus=None, drain_seconds=0.5,
                  library=library, bench_dir=BENCH, output=tmp / name)
    params.update(overrides)
    return argparse.Namespace(**params)


def _load_rows(args):
    report = json.loads((args.output / "metadata.json").read_text(encoding="utf-8"))
    raw = report["raw_rows"]
    assert raw["format"] == "<QQQII" and raw["row_bytes"] == 32
    assert raw["fields"] == ["release_ns", "send_ns", "complete_ns", "bytes_sent", "status"]
    assert raw["clock"] == "CLOCK_MONOTONIC"
    rows = {}
    for phase, count, first in zip(report["phases"], (args.warmup, args.count), (0, args.warmup)):
        assert phase["count"] == count and phase["first_global_id"] == first
        by_index = {}
        assert len(phase["shards"]) == args.shards
        for shard, part in enumerate(phase["shards"]):
            assert part["shard_id"] == shard
            assert part["first_phase_index"] == shard and part["phase_index_stride"] == args.shards
            data = (args.output / part["file"]).read_bytes()
            assert part["row_count"] == count // args.shards
            assert len(data) == part["bytes"] == part["row_count"] * ROW.size
            assert hashlib.sha256(data).hexdigest() == part["sha256"]
            for local, row in enumerate(ROW.iter_unpack(data)):
                index = local * args.shards + shard
                assert index not in by_index
                by_index[index] = row
        assert sorted(by_index) == list(range(count))
        rows[phase["name"]] = by_index
    assert list(rows) == ["warmup", "measure"]
    return report, rows


def _trial(args, **fault):
    with ExitStack() as peers:
        mock = SocketpairEcho(args, peers, **fault)
        client.produce(args, fixture_connector=mock.connect)
        mock.check()
    report, rows = _load_rows(args)
    assert report["config"]["library"] == str(args.library.resolve())
    assert report["hashes"]["library_sha256"] == hashlib.sha256(args.library.read_bytes()).hexdigest()
    assert report["hashes"]["producer_sha256"] == hashlib.sha256((HERE / "client.py").read_bytes()).hexdigest()
    assert report["hashes"]["library_build"]["phase_engine.c"] == (
        hashlib.sha256((BENCH / "phase_engine.c").read_bytes()).hexdigest()
    )
    return report, rows, mock


def _check_success(tmp, library, name, **overrides):
    args = _args(tmp, library, name, **overrides)
    report, rows, mock = _trial(args)
    assert report["complete"] and report["control_complete"], report["errors"]
    worker_ids = {worker["native_thread_id"] for worker in report["workers"]}
    assert len(worker_ids) == args.shards and None not in worker_ids
    claimed = set()
    for shard, worker in enumerate(report["workers"]):
        expected = set(range(shard, args.active, args.shards))
        assert shard == worker["shard_id"]
        assert expected == set(worker["connection_indices"]) and not (expected & claimed)
        claimed.update(expected)
    assert claimed == set(range(args.active))

    received = {request: i for i, requests in enumerate(mock.ids) for request in requests}
    assert len(received) == sum(map(len, mock.ids)) == args.warmup + args.count
    assert sorted(received) == list(range(args.warmup + args.count))
    slots = set()
    for phase in report["phases"]:
        epoch = phase["epoch_ns"]
        count = phase["count"]
        assert phase["grid_end_exclusive_ns"] == epoch + count * NS // args.rate
        assert phase["deadline_ns"] == epoch + (count - 1) * NS // args.rate + NS // 2
        assert phase["last_intended_ns"] == epoch + (count - 1) * NS // args.rate
        for index, (release, send, complete, sent_bytes, status) in rows[phase["name"]].items():
            request = phase["first_global_id"] + index
            intended = epoch + index * NS // args.rate
            assert intended not in slots
            slots.add(intended)
            assert received[request] == index % args.active
            assert intended <= release <= send <= complete < phase["deadline_ns"], (index, intended, release)
            assert (sent_bytes, status) == (args.size, OK)
        for part in phase["shards"]:
            stats = part["engine_stats"]
            assert part["result"] == 0 and part["malformed_ok_rows"] == 0
            assert stats["start_ns"] == epoch and stats["thread_cpu_ns"] > 0
            assert part["native_entry_ns"] <= part["native_return_ns"] <= phase["all_workers_done_ns"]
            assert epoch <= epoch + stats["elapsed_ns"] <= part["native_return_ns"]

    warm, measured = report["phases"]
    assert warm["all_workers_done_ns"] + 100_000_000 <= measured["epoch_ns"]
    assert max(row[2] for row in rows["warmup"].values()) < min(rows["measure"].values())[0]


def _check_failed_trials(tmp, library):
    args = _args(tmp, library, "corrupt", size=64)
    report, rows, mock = _trial(args, corrupt_id=args.warmup + args.count - 1)
    assert not report["complete"] and not report["control_complete"] and not mock.qs
    assert rows["measure"][args.count - 1][3:] == (64, CORRUPT)
    bad = report["phases"][1]["shards"][1]
    assert (bad["result"], bad["global_error_connection"]) == (1, 1)
    assert bad["engine_stats"]["error_status"] == CORRUPT
    assert all(row[-1] == OK for row in rows["warmup"].values())
    assert all(row[-1] == OK for i, row in rows["measure"].items() if i % 2 == 0)

    args = _args(tmp, library, "warmup-corrupt", size=64)
    report, rows, _ = _trial(args, corrupt_id=args.warmup - 1)
    assert not report["complete"] and report["phases"][1]["epoch_ns"] is None
    assert rows["warmup"][args.warmup - 1][3:] == (64, CORRUPT)
    assert all(row == (0, 0, 0, 0, 0) for row in rows["measure"].values())

    args = _args(tmp, library, "bad-k", size=64, shards=1, warmup=0, count=4)
    report, rows, _ = _trial(args, bad_k=args.registered - 1)
    assert not report["complete"] and not report["control_complete"]
    assert "expected b'K', received b'X'" in " ".join(report["errors"])
    assert not rows["warmup"] and all(row[-1] == OK for row in rows["measure"].values())

    def refuse(*unused):
        raise ConnectionRefusedError(errno.ECONNREFUSED, "fixture refused setup")

    args = _args(tmp, library, "refused")
    client.produce(args, fixture_connector=refuse)
    report, rows = _load_rows(args)
    assert not report["complete"] and "ConnectionRefusedError" in " ".join(report["errors"])
    assert all(phase["epoch_ns"] is None for phase in report["phases"])
    assert all(row == (0, 0, 0, 0, 0) for phase in rows.values() for row in phase.values())


def _check_native_bounds_and_deadline(library):
    _, fast = client._load_helpers(BENCH)
    run, _ = client.bind_engine(library, fast)
    with ExitStack() as stack:
        driver, peer = socket.socketpair()
        stack.enter_context(driver)
        stack.enter_context(peer)
        driver.setblocking(False)
        fds = (ctypes.c_int * 1)(driver.fileno())

        def invoke(**overrides):
            rows = (fast.Row * 1)()
            stats = fast.PhaseStats()
            config = dict(fds=fds, active=2, size=64, rate=43, first=4, count=2,
                          drain=150_000_000, epoch=client.clock_ns() + 20_000_000,
                          shard=0, shards=2)
            config.update(overrides)
            result = run(config["fds"], config["active"], config["size"], config["rate"],
                         config["first"], config["count"], config["drain"], config["epoch"],
                         config["shard"], config["shards"], rows, ctypes.byref(stats))
            return result, config, rows[0], stats

        invalid = (
            {"shards": 0}, {"shards": 9}, {"shard": 2}, {"active": 1}, {"count": 3},
            {"active": 258}, {"count": 4_000_002}, {"size": 65}, {"rate": 0},
            {"rate": NS + 1}, {"epoch": 0}, {"epoch": (1 << 64) - 1},
            {"first": (1 << 64) - 1}, {"drain": 0}, {"drain": 3600 * NS + 1},
            {"fds": (ctypes.c_int * 1)(-1)},
        )
        for change in invalid:
            assert invoke(**change)[0] == -1, change
        assert invoke(epoch=client.clock_ns() + 11 * NS)[0] == 1

        # The original global deadline is later than shard zero's only slot.
        result, cfg, row, stats = invoke()
        assert result == 1 and stats.error_status == row.status == TIMEOUT
        assert stats.start_ns == cfg["epoch"]
        original_deadline = cfg["epoch"] + NS // cfg["rate"] + cfg["drain"]
        assert original_deadline <= stats.start_ns + stats.elapsed_ns < original_deadline + 2 * NS
        assert cfg["epoch"] <= row.release_ns <= row.send_ns < original_deadline
        assert row.complete_ns == 0 and row.bytes_sent == 64
        peer.settimeout(1)
        assert _read_exact(peer, 64) == b"\0" * 7 + b"\x04" * 57

        # Late workers use the supplied origin and never release after its deadline.
        result, cfg, row, stats = invoke(epoch=client.clock_ns() - NS)
        assert result == 1 and stats.error_status == TIMEOUT and stats.start_ns == cfg["epoch"]
        assert (row.release_ns, row.send_ns, row.complete_ns, row.bytes_sent, row.status) == (0,) * 5
        peer.setblocking(False)
        try:
            data = peer.recv(1)
        except BlockingIOError:
            pass
        else:
            raise AssertionError(f"unexpected wire data or shutdown: {data!r}")


def _check_exact_schedule(tmp):
    # Compile the generated scheduler with a clock that visits every nanosecond.
    # Poll reports no readiness, so the real release loop fills the rows up to
    # its synthetic deadline without wall-clock jitter or any socket I/O.
    source, header = build_engine._engine_sources(BENCH)
    clock_fixture = """
#include <inttypes.h>
#include <stdio.h>

static uint64_t fixture_now;

static int fixture_clock_gettime(clockid_t clock, struct timespec *out)
{
    (void)clock;
    out->tv_sec = (time_t)(fixture_now / 1000000000);
    out->tv_nsec = (long)(fixture_now % 1000000000);
    return 0;
}

static int fixture_poll(struct pollfd *fds, nfds_t count, int timeout)
{
    (void)timeout;
    for (nfds_t i = 0; i < count; ++i)
        fds[i].revents = 0;
    ++fixture_now;
    return 0;
}

#define clock_gettime fixture_clock_gettime
#define poll fixture_poll
"""
    source = build_engine._replace(source, "static bool read_clock(",
                                  clock_fixture + "\nstatic bool read_clock(")
    source += r"""

int main(void)
{
    enum { shards = 2, count = 18, rate = 300000007 };
    const uint64_t epoch = 2999999995;
    const int fd = 0; /* fixture_poll never uses the descriptor */
    for (uint32_t shard = 0; shard < shards; ++shard) {
        struct wr_row rows[count / shards] = {0};
        struct wr_phase_stats stats = {0};
        fixture_now = epoch;
        int result = wr_run_shard(&fd, shards, 64, rate, 0, count, 32,
                                  epoch, shard, shards, rows, &stats);
        if (result != 1 || stats.error_status != WR_TIMEOUT) {
            fprintf(stderr, "schedule fixture: shard %u returned %d, status %u\n",
                    shard, result, stats.error_status);
            return 1;
        }
        for (size_t local = 0; local < count / shards; ++local)
            printf("%" PRIu64 "\n", rows[local].release_ns);
    }
    return 0;
}
"""
    generated = tmp / "exact-schedule.c"
    generated.write_text(source, encoding="utf-8")
    (tmp / "phase_engine.h").write_text(header, encoding="utf-8")
    probe = tmp / "exact-schedule"
    subprocess.run(["cc", "-std=c11", "-O3", "-Wall", "-Wextra", "-Werror",
                    str(generated), "-o", str(probe)], check=True, timeout=60)
    releases = subprocess.check_output([str(probe)], text=True, timeout=5)
    actual = [int(ns) for ns in releases.splitlines()]
    expected = [2_999_999_995 + index * NS // 300_000_007
                for shard in range(2) for index in range(shard, 18, 2)]
    assert actual == expected, (actual, expected)


def main():
    with tempfile.TemporaryDirectory(prefix="wr-shard-check-") as directory:
        tmp = Path(directory)
        library = tmp / "libwrshard.so"
        subprocess.run([sys.executable, "-B", str(HERE / "build_engine.py"), str(BENCH), str(library)],
                       check=True, timeout=65)
        bad = tmp / "bad-pin"
        bad.mkdir()
        (bad / "phase_engine.c").write_bytes((BENCH / "phase_engine.c").read_bytes() + b"\n")
        try:
            build_engine.build(bad, tmp / "bad.so")
        except ValueError as exc:
            assert "SHA-256" in str(exc)
        else:
            raise AssertionError("changed pinned source accepted")
        assert not (tmp / "bad.so").exists()
        with ExitStack() as cwd:
            cwd.callback(os.chdir, Path.cwd())
            os.chdir(tmp)
            with patch.object(ctypes, "CDLL", wraps=ctypes.CDLL) as load:
                _check_success(tmp, Path(library.name), "two-shard")
            load.assert_called_once_with(str(library.resolve()))
        _check_success(tmp, library, "eight-shard", size=64, shards=8, registered=10, active=8,
                       warmup=8, count=16, rate=151)
        _check_failed_trials(tmp, library)
        _check_native_bounds_and_deadline(library)
        _check_exact_schedule(tmp)
    print("PASS: basename loading, exact C schedule, 2/8 shard grids, wire IDs and payloads, "
          "phase drains, raw rows and SHA-256, corruption, bad K, refusal, bounds and absolute timeout")


if __name__ == "__main__":
    main()

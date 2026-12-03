"""Run both client pacing modes against the same TCP wire fixture."""
import csv
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading


def receive(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise EOFError("peer closed during fixture")
        data.extend(chunk)
    return bytes(data)


def run(output, pacing):
    errors = []
    with socket.socket() as listener:
        listener.settimeout(5)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)

        def serve():
            try:
                with listener.accept()[0] as peer:
                    peer.settimeout(5)
                    assert receive(peer, 1) == b"H"
                    peer.sendall(b"R")
                    for i in range(16):
                        frame = receive(peer, 64)
                        assert frame == i.to_bytes(8, "big") + bytes([i]) * 56
                        peer.sendall(frame)
                    assert receive(peer, 1) == b"Q"
                    peer.sendall(b"K")
            except Exception as exc:
                errors.append(repr(exc))

        responder = threading.Thread(target=serve, daemon=True)
        responder.start()
        command = [
            sys.executable, str(Path(__file__).with_name("echo_client.py")),
            "--host", "127.0.0.1", "--port", str(listener.getsockname()[1]),
            "--registered", "1", "--active", "1", "--warmup", "4",
            "--count", "12", "--size", "64", "--rate", "137",
            "--drain-seconds", "3", "--output", str(output),
        ]
        if pacing:
            command += ["--pacing", pacing]
        proc = subprocess.run(command, timeout=10, capture_output=True, text=True)
        responder.join(timeout=6)
        assert not errors and not responder.is_alive(), errors
        assert proc.returncode == 0, proc.stderr

    summary = json.loads((output / "summary.json").read_text())
    assert summary["complete"] and summary["config"]["pacing"] == (pacing or "spin")
    with (output / "requests.csv").open() as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 16
    for row in rows:
        intended, release, sent, complete = map(
            int, (row[k] for k in ("intended_ns", "release_ns", "send_ns", "complete_ns"))
        )
        assert row["status"] == "ok" and intended <= release <= sent <= complete
    for phase in ("warmup", "measure"):
        part = [row for row in rows if row["phase"] == phase]
        info = summary["phases"][phase]
        assert len(part) == info["validated"]
        assert 0 < info["thread_cpu_ns"] <= info["elapsed_ns"] + 2_000_000, info
        assert 1 <= info["max_outstanding_per_connection"] <= len(part)
        first = int(part[0]["intended_ns"])
        assert all(int(row["intended_ns"]) - first == i * 1_000_000_000 // 137
                   for i, row in enumerate(part))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        for mode in (None, "selector", "spin"):
            run(Path(tmp) / (mode or "default"), mode)
    print("Both pacing modes preserved framing, exact schedules, timestamps and phase CPU evidence.")

"""Check sampled client output with connected Unix socket pairs inside the controller."""
import csv
import json
from pathlib import Path
import socket
import tempfile
import threading
from unittest.mock import patch

import echo_client
from check_pacing import receive


def exercise(folder, mode, warmup):
    client, peer = socket.socketpair()
    errors = []
    def echo():
        try:
            with peer:
                peer.settimeout(4)
                assert receive(peer, 1) == b"H"
                peer.sendall(b"R")
                for index in range(warmup + 13):
                    frame = receive(peer, 64)
                    assert frame == index.to_bytes(8, "big") + bytes([index]) * 56
                    peer.sendall(frame)
                assert receive(peer, 1) == b"Q"
                peer.sendall(b"K")
        except Exception as exc:
            errors.append(repr(exc))

    args = ["--host","127.0.0.1","--port","1","--registered","1","--active","1",
            "--size","64","--rate","137","--count","13","--warmup",str(warmup),
            "--drain-seconds","3","--output",str(folder)]
    if mode:
        args.extend(["--pacing",mode])
    thread = threading.Thread(target=echo,daemon=True)
    thread.start()
    # Supply an already-connected fd. The normal CLI handles H/R, phases,
    # socket readiness, payload validation, Q/K, EOF and output generation.
    with client, patch.object(echo_client, "_resolve", return_value=[None]), \
            patch.object(echo_client, "_connect", return_value=client):
        assert echo_client.main(args) == 0
    thread.join(timeout=5)
    assert not errors and not thread.is_alive(), errors
    summary = json.loads((folder/"summary.json").read_text())
    assert summary["complete"] and summary["config"]["pacing"] == (mode or "spin")
    with (folder/"requests.csv").open() as handle:
        rows = list(csv.DictReader(handle))
    for phase in ("warmup","measure"):
        group = [row for row in rows if row["phase"] == phase]
        stats = summary["phases"][phase]
        assert len(group) == stats["validated"] == (warmup if phase == "warmup" else 13)
        if not group:
            assert stats["thread_cpu_ns"] == stats["max_outstanding_per_connection"] == 0
            continue
        assert 0 < stats["thread_cpu_ns"] <= stats["elapsed_ns"] + 2_000_000
        assert 1 <= stats["max_outstanding_per_connection"] <= len(group)
        origin = int(group[0]["intended_ns"])
        for index, row in enumerate(group):
            intended, released, sent, done = (int(row[key]) for key in
                ("intended_ns","release_ns","send_ns","complete_ns"))
            assert intended == origin + index*1_000_000_000//137
            assert row["status"] == "ok" and intended <= released <= sent <= done


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        for index, mode in enumerate((None,"spin","selector")):
            exercise(Path(temp)/str(index),mode,0 if index==1 else 3)
    print("Connected-pair CLI checks passed for spin, selector and zero-warmup accounting.")

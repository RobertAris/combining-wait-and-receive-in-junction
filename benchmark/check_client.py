"""Independent socket-pair acceptance checks for the two-node echo client."""

import socket
import threading

import echo_client


def take(peer, size):
    data = bytearray()
    while len(data) < size:
        block = peer.recv(size - len(data))
        if not block:
            raise AssertionError("client closed before all requests arrived")
        data.extend(block)
    return bytes(data)


def exercise(frame_size, corrupt=False, lose_idle=False, bad_ack=False):
    pairs = [socket.socketpair() for _ in range(3)]
    clients, peers = zip(*pairs)
    for peer in peers:
        peer.settimeout(3)
    errors = []

    def responder():
        try:
            for peer in peers:
                assert take(peer, 1) == b"H"
            if lose_idle:
                peers[2].close()
            peers[0].sendall(b"R")
            for indices in ((0, 1), (2, 3, 4, 5, 6, 7)):
                frames = []
                for offset, idx in enumerate(indices):
                    peer = peers[offset % 2]
                    data = take(peer, frame_size)
                    assert data == idx.to_bytes(8, "big") + bytes([idx]) * (frame_size - 8)
                    frames.append((peer, data))
                # Hold all responses until all requests are sent. A closed-loop
                # client stalls here. Split frames to exercise stream assembly.
                for peer, data in frames:
                    if corrupt and data[:8] == (4).to_bytes(8, "big"):
                        data = data[:-1] + bytes([data[-1] ^ 1])
                    peer.sendall(data[:3])
                    peer.sendall(data[3:])
            if not corrupt and not lose_idle:
                for index, peer in enumerate(peers):
                    assert take(peer, 1) == b"Q"
                    peer.sendall(b"X" if bad_ack and index == 2 else b"K")
        except Exception as exc:
            errors.append(exc)
        finally:
            for peer in peers:
                peer.close()

    thread = threading.Thread(target=responder, daemon=True)
    thread.start()
    try:
        rows = echo_client.run_trial(list(clients), active=2, size=frame_size,
                                     rate=1000, warmup=2, count=6, drain_seconds=2)
    finally:
        for client in clients:
            client.close()
        thread.join(timeout=4)
    assert not thread.is_alive()
    # The corrupt run may abort the stream immediately after observing bad data.
    if not corrupt and not lose_idle:
        assert not errors, errors
    assert len(rows) == 8
    assert [r["index"] for r in rows] == list(range(8))
    assert [r["connection"] for r in rows] == [0, 1, 0, 1, 0, 1, 0, 1]
    assert [r["phase"] for r in rows] == ["warmup"] * 2 + ["measure"] * 6
    if corrupt:
        assert rows[4]["status"] != "ok"
        return
    if lose_idle or bad_ack:
        assert any(r["status"] != "ok" or r.get("trial_errors") for r in rows)
        return
    for r in rows:
        assert r["status"] == "ok"
        assert r["intended_ns"] <= r["send_ns"] <= r["complete_ns"]
    for group in (rows[:2], rows[2:]):
        assert [r["intended_ns"] - group[0]["intended_ns"] for r in group] == [
            i * 1_000_000 for i in range(len(group))
        ]
    assert rows[2]["intended_ns"] >= max(r["complete_ns"] for r in rows[:2])


if __name__ == "__main__":
    exercise(64)
    exercise(4096)
    exercise(64, corrupt=True)
    exercise(64, lose_idle=True)
    exercise(64, bad_ack=True)
    print("Echo client passed wire barriers, open-loop dispatch, timing, corruption and idle EOF checks.")

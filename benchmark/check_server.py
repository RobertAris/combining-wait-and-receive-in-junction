"""Exercise the Linux epoll modes with a real TCP peer on loopback."""

import argparse
import concurrent.futures
import json
import socket
import subprocess


def receive(sock, size):
    out = bytearray()
    while len(out) < size:
        block = sock.recv(size - len(out))
        if not block:
            raise RuntimeError("unexpected EOF during echo")
        out.extend(block)
    return bytes(out)


def trial(exe, mode, size, partial_fin=False):
    args = [exe, "--mode", mode, "--bind", "127.0.0.1", "--port", "0",
            "--registered", "3", "--size", str(size), "--warmup", "1", "--count", "4"]
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    clients = []
    try:
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            future = pool.submit(process.stderr.readline)
            try:
                line = future.result(timeout=8).strip()
            except concurrent.futures.TimeoutError:
                process.kill()
                raise
        assert line.startswith("LISTENING "), line
        port = int(line.split()[1])
        for _ in range(3):
            clients.append(socket.create_connection(("127.0.0.1", port), timeout=3))
        first, second, _ = clients
        for sock in clients:
            sock.sendall(b"H")
        assert receive(first, 1) == b"R"
        warm = b"w" * size
        first.sendall(warm[:7])
        first.sendall(warm[7:])
        assert receive(first, size) == warm
        if partial_fin:
            second.sendall(b"incomplete")
            second.shutdown(socket.SHUT_WR)
            _, err = process.communicate(timeout=6)
            assert process.returncode != 0, err
            return
        a, b, c, d = (bytes([i]) * size for i in range(4))
        first.sendall(a + b)
        second.sendall(c[:3])
        second.sendall(c[3:] + d)
        assert receive(first, 2 * size) == a + b
        assert receive(second, 2 * size) == c + d
        for sock in clients:
            sock.sendall(b"Q")
        for sock in clients:
            assert receive(sock, 1) == b"K"
            assert sock.recv(1) == b""
        out, err = process.communicate(timeout=6)
        assert process.returncode == 0, err
        report = json.loads(out)
        assert report["mode"] == mode
        assert report["warmup_completed"] == 1
        assert report["measured_completed"] == 4
        assert 0 <= report["cpu_start_ns"] <= report["cpu_end_ns"]
    finally:
        for sock in clients:
            sock.close()
        if process.poll() is None:
            process.kill()
        process.communicate()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable")
    exe = parser.parse_args().executable
    for mode in ["direct", "wrapper"]:
        for size in [64, 4096]:
            trial(exe, mode, size)
        trial(exe, mode, 64, partial_fin=True)
    print("Six TCP trials passed, including fragment, coalescing, idle connection and partial FIN.")

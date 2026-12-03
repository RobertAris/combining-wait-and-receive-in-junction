#!/usr/bin/env python3
"""Stock Linux peer for test_guest IPV4 PORT, with no Junction dependency.

Each connection starts with its role byte. The guest replies R when ready.
L: q, wait for S, abcdefghijk, wait for K.
F: x, wait for S, fin-tail and FIN, wait for K.
C: close!, wait for K.
D: z, then abortive close. On separate connection X: R, A, T, K.
A acknowledges the guest's held data. T follows the peer's abortive close.
"""

import argparse
import json
import socket
import struct
import sys
import time


IO_SECONDS = 5.0
RUN_SECONDS = 20.0
LINGER_OFF = struct.pack("ii", 0, 0)
LINGER_RESET = struct.pack("ii", 1, 0)


class Peer:
    def __init__(self, address):
        self.address = address
        self.deadline = time.monotonic() + RUN_SECONDS
        self.phase = "startup"

    def arm(self, sock):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("peer run deadline expired")
        sock.settimeout(min(IO_SECONDS, left))

    def send(self, sock, data):
        self.arm(sock)
        sock.sendall(data)

    def expect(self, sock, marker):
        self.arm(sock)
        received = sock.recv(1)
        if received != marker:
            raise ValueError(f"expected marker {marker!r}, got {received!r}")

    def connect(self, role):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self.arm(sock)
            sock.connect(self.address)
            self.send(sock, role)
        except (OSError, ValueError):
            sock.close()
            raise
        return sock

    def run(self):
        self.phase = "partials"
        with self.connect(b"L") as data:
            self.expect(data, b"R")
            self.send(data, b"q")
            self.expect(data, b"S")
            self.send(data, b"abcdefghijk")
            self.expect(data, b"K")

        self.phase = "stale/FIN"
        with self.connect(b"F") as data:
            self.expect(data, b"R")
            self.send(data, b"x")
            self.expect(data, b"S")
            self.send(data, b"fin-tail")
            data.shutdown(socket.SHUT_WR)
            self.expect(data, b"K")

        self.phase = "close while held"
        with self.connect(b"C") as data:
            self.expect(data, b"R")
            self.send(data, b"close!")
            self.expect(data, b"K")

        self.phase = "reset while held"
        with self.connect(b"D") as data, self.connect(b"X") as control:
            data.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, LINGER_OFF)
            self.expect(control, b"R")
            # Send exactly the byte the guest validates before acknowledging.
            self.send(data, b"z")
            self.expect(control, b"A")
            data.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, LINGER_RESET)
            data.close()
            self.send(control, b"T")
            self.expect(control, b"K")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("ipv4", metavar="IPV4")
    parser.add_argument("port", metavar="PORT")
    args = parser.parse_args()
    try:
        socket.inet_pton(socket.AF_INET, args.ipv4)
    except OSError:
        parser.error("IPV4 must be a numeric IPv4 address")
    if not args.port.isascii() or not args.port.isdecimal():
        parser.error("PORT must be a decimal integer in 1-65535")
    digits = args.port.lstrip("0")
    if not digits or len(digits) > 5 or int(digits) > 65535:
        parser.error("PORT must be a decimal integer in 1-65535")

    peer = Peer((args.ipv4, int(digits)))
    try:
        peer.run()
    except (OSError, ValueError) as error:
        print(f"FAIL peer {peer.phase}: {error}", file=sys.stderr)
        return 1
    print(json.dumps({"status": "PASS", "role": "peer"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

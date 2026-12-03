#!/usr/bin/env python3
"""Drive the real peer CLI with a bounded TCP loopback mock of the guest."""

from contextlib import contextmanager, ExitStack
import errno
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import time


PEER = Path(__file__).with_name("test_peer.py")
STEP_SECONDS = 2.0
TRANSCRIPT_SECONDS = 8.0
STALL_LIMIT_SECONDS = 8.0


def remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("fixture deadline expired")
    return left


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def expect(sock, expected, deadline):
    step = min(deadline, time.monotonic() + STEP_SECONDS)
    received = bytearray()
    while len(received) < len(expected):
        sock.settimeout(remaining(step))
        data = sock.recv(len(expected) - len(received))
        if not data:
            break
        received.extend(data)
    require(received == expected, f"expected {expected!r}, got {bytes(received)!r}")


def send(sock, data, deadline):
    sock.settimeout(min(STEP_SECONDS, remaining(deadline)))
    sock.sendall(data)


def expect_quiet(sock, deadline, before):
    readable, _, _ = select.select([sock], [], [], min(0.04, remaining(deadline)))
    require(not readable, f"peer made the data socket readable before {before}")


@contextmanager
def accept_role(listener, role, deadline):
    listener.settimeout(min(STEP_SECONDS, remaining(deadline)))
    sock, _ = listener.accept()
    with sock:
        expect(sock, role, deadline)
        yield sock


def tcp_fixture_available():
    if os.getenv("PEER_CHECK_FORCE_SOCKETPAIR") == "1":
        return False
    return True

TCP_FIXTURE = tcp_fixture_available()
PAIR_CHILD = """
import os, runpy, socket, sys, struct
actual = socket.socket
fds = iter(map(int, os.environ['PEER_FIXTURE_FDS'].split(',')))
class InheritedSocket(actual):
    def __init__(self,*args):
        super().__init__(fileno=next(fds))
    def connect(self,addr):
        pass
    def close(self):
        if self.fileno() >= 0:
            linger = self.getsockopt(socket.SOL_SOCKET, socket.SO_LINGER, 8)
            if struct.unpack('ii', linger) == (1,0):
                print('fixture: abortive linger at close', file=sys.stderr, flush=True)
        super().close()
socket.socket = InheritedSocket
sys.argv=sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
"""

class PairListener:
    def __init__(self,pairs): self.peers=iter(pair[1] for pair in pairs)
    def settimeout(self,value): pass
    def accept(self): return next(self.peers), None


@contextmanager
def run_peer():
    with ExitStack() as stack:
        if TCP_FIXTURE:
            listener = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            listener.bind(("127.0.0.1", 0))
            listener.listen(4)
            host,port=listener.getsockname()
            cmd=[sys.executable,"-B",str(PEER),host,str(port)]
            kwargs={}
        else:
            pairs=[socket.socketpair() for _ in range(5)]
            for pair in pairs:
                for endpoint in pair: stack.enter_context(endpoint)
            fds=tuple(pair[0].fileno() for pair in pairs)
            listener=PairListener(pairs)
            cmd=[sys.executable,"-B","-c",PAIR_CHILD,str(PEER),"127.0.0.1","1"]
            kwargs=dict(pass_fds=fds,env={**os.environ,"PEER_FIXTURE_FDS":",".join(map(str,fds))})
        proc = subprocess.Popen(cmd,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,text=True,**kwargs)
        if not TCP_FIXTURE:
            for app,_ in pairs: app.close()
        try:
            yield listener, proc
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=STEP_SECONDS)


def check_transcript():
    deadline = time.monotonic() + TRANSCRIPT_SECONDS
    with run_peer() as (listener, proc):
        with accept_role(listener, b"L", deadline) as data:
            send(data, b"R", deadline)
            expect(data, b"q", deadline)
            expect_quiet(data, deadline, "partial-release marker S")
            send(data, b"S", deadline)
            expect(data, b"abcdefghijk", deadline)
            send(data, b"K", deadline)

        with accept_role(listener, b"F", deadline) as data:
            send(data, b"R", deadline)
            expect(data, b"x", deadline)
            expect_quiet(data, deadline, "stale-timeout marker S")
            send(data, b"S", deadline)
            expect(data, b"fin-tail", deadline)
            data.settimeout(min(STEP_SECONDS, remaining(deadline)))
            require(data.recv(1) == b"", "expected real TCP EOF after fin-tail")
            send(data, b"K", deadline)

        with accept_role(listener, b"C", deadline) as data:
            send(data, b"R", deadline)
            expect(data, b"close!", deadline)
            send(data, b"K", deadline)

        with accept_role(listener, b"D", deadline) as data:
            with accept_role(listener, b"X", deadline) as control:
                send(control, b"R", deadline)
                expect(data, b"z", deadline)
                expect_quiet(data, deadline, "held-data acknowledgement A")
                send(control, b"A", deadline)
                expect(control, b"T", deadline)
                data.settimeout(min(STEP_SECONDS, remaining(deadline)))
                try:
                    unexpected = data.recv(1)
                except ConnectionResetError as error:
                    require(error.errno == errno.ECONNRESET, f"wrong reset error: {error}")
                else:
                    if TCP_FIXTURE or unexpected != b"":
                        raise AssertionError(f"expected abortive close, recv returned {unexpected!r}")
                send(control, b"K", deadline)

        stdout, stderr = proc.communicate(timeout=remaining(deadline))
        require(proc.returncode == 0, f"peer exited {proc.returncode}: {stderr.strip()}")
        if not TCP_FIXTURE:
            require(stderr.count("fixture: abortive linger at close")==1,
                    f"expected exactly one configured abortive close, got {stderr!r}")
        require(json.loads(stdout) == {"status": "PASS", "role": "peer"},
                f"unexpected peer result: {stdout!r}")


def check_stalled_handshake():
    started = time.monotonic()
    deadline = started + STALL_LIMIT_SECONDS
    with run_peer() as (listener, proc):
        with accept_role(listener, b"L", deadline):
            # Keep the socket open without sending R. The peer must time out.
            stdout, stderr = proc.communicate(timeout=remaining(deadline))
            require(proc.returncode == 1 and not stdout,
                    f"stalled peer returned {proc.returncode}: {stdout!r} {stderr!r}")
            require("FAIL peer partials" in stderr and "timed out" in stderr.lower(),
                    f"missing stalled protocol diagnostic: {stderr!r}")
            require(time.monotonic() - started >= 1.0,
                    "peer reported a timeout without waiting for the marker")


def main():
    for check in (check_transcript, check_stalled_handshake):
        try:
            check()
        except (AssertionError, OSError, ValueError, subprocess.TimeoutExpired) as error:
            print(f"FAIL {check.__name__}: {error}", file=sys.stderr)
            return 1
    print(json.dumps({"status": "PASS", "cases": ["peer_tcp_fin_reset" if TCP_FIXTURE else "local_stream_fin_and_requested_abort", "peer_timeout"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
r"""Collect a paired CLOCK_MONOTONIC witness on allocation 331446.

Run server on node0 and client on node1 with the same --case (arguments.json
id), --nonce (fresh 32 lowercase hex digits) and --seconds (default 40).
The server listens on 128.110.219.24:45189 and accepts one connection from
128.110.219.29. Both roles pin to CPU 0 and verify their local boot, hostname
and host time namespace before opening a socket.
Start the client after the server transcript header appears and within 15 s
of server readiness. Arrange for the exchange to span both sampler endpoints.
The client requests a stamp on a nominal 10 ms grid. Each role flushes
records to a new JSONL file and retains the prefix if the exchange fails.
Run these commands on the two hosts in server, client order.
  python3 -B lan_witness.py server --case CASE --nonce NONCE --seconds 40 --output SERVER.jsonl
  python3 -B lan_witness.py client --case CASE --nonce NONCE --seconds 40 --output CLIENT.jsonl
Transfer both transcripts and replay with the original allocation and software pins.
  python3 -B lan_witness.py refine SUMMARY.json TRIAL CLIENT.jsonl SERVER.jsonl \
      --allocation ALLOCATION.json --software SOFTWARE.json --nonce NONCE --seconds 40 --output REFINED.json
Use the original summary for trials without a verified refinement.

Verification uses operator-retained logs from both hosts. It cross-checks the
stamps and receipts and checks the final wire token against the case and nonce.
"""

import argparse
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import socket
import struct
import sys
import time


NS = 1_000_000_000
PERIOD_NS = 10_000_000
STARTUP_SECONDS = 15
EXCHANGE_NS = NS // 2
PORT = 45189
CLOCK = "CLOCK_MONOTONIC"
TIME_NAMESPACE = "time:[4026531834]"
DOMAIN = "jahnke-331446.cis-7000-fa26-pg0.utah.cloudlab.us"
TRANSCRIPT_VERSION = 2
REQUEST = struct.Struct("!32sIQ")
STAMP = struct.Struct("!Q")
RECEIPT = struct.Struct("!IQQ")
MAX_LINE = 2048


@dataclass(frozen=True)
class Host:
    address: str
    hostname: str
    boot: str

    def identity(self):
        return {"hostname": self.hostname, "boot_id": self.boot, "clock": CLOCK,
                "time_namespace": TIME_NAMESPACE, "cpu": 0}


HOSTS = {
    "server": Host("128.110.219.24", f"node0.{DOMAIN}", "e7795163-e8d9-40ca-835d-1d6c8214b6a5"),
    "client": Host("128.110.219.29", f"node1.{DOMAIN}", "76b515bc-1492-4e0d-b25a-76184e03b57b"),
}


@dataclass(frozen=True)
class Session:
    case: str
    nonce: str
    seconds: int

    def __post_init__(self):
        require(isinstance(self.case, str)
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", self.case), "invalid case ID")
        require(isinstance(self.nonce, str) and re.fullmatch(r"[0-9a-f]{32}", self.nonce),
                "nonce must contain 32 lowercase hex digits")
        require(type(self.seconds) is int and 1 <= self.seconds <= 40, "seconds must be in 1..40")

    @property
    def count(self):
        return self.seconds * (NS // PERIOD_NS)

    def token(self):
        return hashlib.sha256(f"lan-witness-v1/{self.case}/{self.nonce}/{self.seconds}".encode("ascii")).digest()

    def header(self, role, hosts, port, identity):
        return {"kind": "header", "version": TRANSCRIPT_VERSION, "role": role, "case": self.case,
                "nonce": self.nonce, "seconds": self.seconds, "period_ns": PERIOD_NS, "identity": identity,
                "server_endpoint": [hosts["server"].address, port], "client_address": hosts["client"].address}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def now():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC)


def linux_identity(host):
    require(sys.platform == "linux", "collection requires Linux")
    hostname = socket.gethostname().removesuffix(".").lower()
    boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    namespace = os.readlink("/proc/self/ns/time")
    require(hostname == host.hostname and boot == host.boot, "local hostname or boot mismatch")
    require(namespace == TIME_NAMESPACE, "local time namespace mismatch")
    os.sched_setaffinity(0, {0})
    affinity = os.sched_getaffinity(0)
    require(affinity == {0} and now() > 0, "local CPU0 affinity or monotonic clock check failed")
    return {"hostname": hostname, "boot_id": boot, "clock": CLOCK,
            "time_namespace": namespace, "cpu": next(iter(affinity))}


def append(log, kind, **fields):
    log.write(json.dumps({"kind": kind, **fields}, separators=(",", ":")) + "\n")
    log.flush()


def set_timeout(conn, deadline):
    remaining = deadline - now()
    if remaining <= 0:
        raise TimeoutError("LAN witness exchange deadline expired")
    conn.settimeout(remaining / NS)


def send(conn, payload, deadline):
    set_timeout(conn, deadline)
    conn.sendall(payload)


def receive(conn, size, deadline):
    data = bytearray()
    while len(data) < size:
        set_timeout(conn, deadline)
        block = conn.recv(size - len(data))
        require(block, "unexpected EOF in LAN witness frame")
        data.extend(block)
    return bytes(data)


def expect_eof(conn, deadline):
    set_timeout(conn, deadline)
    require(conn.recv(1) == b"", "unexpected bytes after the final LAN witness exchange")


def serve(conn, log, session, started):
    limit = started + (session.seconds + 1) * NS
    previous_after = previous_stamp = 0
    token = session.token()
    for seq in range(1, session.count + 1):
        deadline = min(limit, now() + EXCHANGE_NS)
        request = receive(conn, REQUEST.size, deadline)
        received_token, received_seq, before = REQUEST.unpack(request)
        require(received_token == token and received_seq == seq and previous_after < before,
                "server request nonce, case, sequence or time mismatch")
        stamp = now()
        require(previous_stamp < stamp, "server clock did not increase")
        append(log, "stamp", seq=seq, client_before_ns=before, server_ns=stamp)
        send(conn, request + STAMP.pack(stamp), deadline)
        receipt_seq, receipt_stamp, after = RECEIPT.unpack(receive(conn, RECEIPT.size, deadline))
        require(receipt_seq == seq and receipt_stamp == stamp and before < after, "invalid client receipt")
        append(log, "receipt", seq=seq, client_after_ns=after)
        previous_after, previous_stamp = after, stamp
    expect_eof(conn, min(limit, now() + EXCHANGE_NS))
    conn.shutdown(socket.SHUT_WR)
    return received_token


def sample(conn, log, session, started):
    limit = started + session.seconds * NS
    previous_after = previous_stamp = 0
    token = session.token()
    for seq in range(1, session.count + 1):
        tick = started + (seq - 1) * PERIOD_NS
        while (remaining := tick - now()) > 0:
            time.sleep(remaining / NS)
        before = now()
        deadline = min(limit, before + EXCHANGE_NS)
        require(previous_after < before, "client clock did not increase")
        request = REQUEST.pack(token, seq, before)
        send(conn, request, deadline)
        response = receive(conn, REQUEST.size + STAMP.size, deadline)
        after = now()
        stamp, = STAMP.unpack_from(response, REQUEST.size)
        require(response[:REQUEST.size] == request and after > before and stamp > previous_stamp,
                "client response nonce, case, sequence or time mismatch")
        require(after < limit, "client recording interval expired")
        append(log, "sample", seq=seq, client_before_ns=before, server_ns=stamp, client_after_ns=after)
        send(conn, RECEIPT.pack(seq, stamp, after), deadline)
        previous_after, previous_stamp = after, stamp
    conn.shutdown(socket.SHUT_WR)
    expect_eof(conn, now() + EXCHANGE_NS)
    return response[:len(token)]


def record_exchange(role, session, conn, client_port, log):
    started = now()
    append(log, "connection", client_port=client_port, started_ns=started)
    exchange = serve if role == "server" else sample
    wire_token = exchange(conn, log, session, started)
    append(log, "complete", count=session.count, wire_token=wire_token.hex())


def collect(role, session, output, *, hosts=HOSTS, port=PORT, identify=linux_identity):
    """The injectable host and identity inputs are for the local fixture only."""
    identity = identify(hosts[role])
    require(identity == hosts[role].identity(), f"{role} identity mismatch")
    server, client = hosts["server"].address, hosts["client"].address
    with output.open("x", encoding="ascii") as log, socket.socket(socket.AF_INET, socket.SOCK_STREAM) as transport:
        transport.settimeout(STARTUP_SECONDS)
        if role == "server":
            transport.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            transport.bind((server, port))
            transport.listen(1)
            port = transport.getsockname()[1]
        else:
            transport.bind((client, 0))
        header = session.header(role, hosts, port, identity)
        append(log, **header)
        if role == "server":
            conn, (peer, client_port) = transport.accept()
            transport.close()
        else:
            transport.connect((server, port))
            conn = transport
            peer, client_port = conn.getsockname()
        with conn:
            require(peer == client and client_port > 0, "wrong LAN witness client address or port")
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            record_exchange(role, session, conn, client_port, log)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def verify_transcripts(session, client, server, *, hosts=HOSTS, port=PORT):
    """Check both complete log streams against the expected session and each other."""
    from profile_window import witness

    def records(source, digest, path):
        while line := source.readline(MAX_LINE + 1):
            require(len(line) <= MAX_LINE and line.endswith(b"\n"), f"{path}: invalid transcript line")
            digest.update(line)
            yield witness.json_object(line, str(path))

    def take(rows, kind, *fields):
        row = next(rows, None)
        require(row is not None and row.get("kind") == kind and row.keys() == {"kind", *fields},
                f"expected complete LAN witness {kind} record")
        for field in fields:
            require(witness.integer(row[field], field, 1) < 2**64, f"{field}: out of range")
        return row

    client_digest, server_digest = hashlib.sha256(), hashlib.sha256()
    with client.open("rb") as cf, server.open("rb") as sf:
        cr, sr = records(cf, client_digest, client), records(sf, server_digest, server)
        for role, rows in (("client", cr), ("server", sr)):
            expected = session.header(role, hosts, port, hosts[role].identity())
            require(canonical(next(rows, None)) == canonical(expected),
                    f"{role} transcript header does not match role, identity, case, nonce or duration")
        cc, sc = (take(rows, "connection", "client_port", "started_ns") for rows in (cr, sr))
        require(cc["client_port"] == sc["client_port"] <= 65535, "LAN witness TCP connection mismatch")
        pairs = []
        last_after = last_stamp = 0
        for seq in range(1, session.count + 1):
            crow = take(cr, "sample", "seq", "client_before_ns", "server_ns", "client_after_ns")
            srow = take(sr, "stamp", "seq", "client_before_ns", "server_ns")
            ack = take(sr, "receipt", "seq", "client_after_ns")
            before, stamp, after = (crow[key] for key in ("client_before_ns", "server_ns", "client_after_ns"))
            require(crow["seq"] == srow["seq"] == ack["seq"] == seq
                    and (before, stamp, after) ==
                    (srow["client_before_ns"], srow["server_ns"], ack["client_after_ns"]),
                    f"LAN witness {seq}: client/server exchange mismatch")
            require(last_after < before < after and last_stamp < stamp,
                    f"LAN witness {seq}: nonmonotonic clock or overlapping exchanges")
            require(cc["started_ns"] + (seq - 1) * PERIOD_NS <= before < after
                    < cc["started_ns"] + session.seconds * NS
                    and after - before < EXCHANGE_NS
                    and sc["started_ns"] <= stamp < sc["started_ns"] + (session.seconds + 1) * NS,
                    f"LAN witness {seq}: sample outside recorded session or exchange deadline")
            pairs.append({key: value for key, value in crow.items() if key != "kind"})
            last_after, last_stamp = after, stamp
        completion = {"kind": "complete", "count": session.count, "wire_token": session.token().hex()}
        for role, rows in (("client", cr), ("server", sr)):
            require(canonical(next(rows, None)) == canonical(completion) and next(rows, None) is None,
                    f"{role} LAN witness completion count, wire token or trailing data mismatch")
    return pairs, {"client": client_digest.hexdigest(), "server": server_digest.hexdigest()}


def intersect_cut(cut, rows, times):
    before, after = cut["server_ns_bounds"]
    left = bisect_left(times, before) - 1
    right = bisect_right(times, after)
    require(left >= 0 and right < len(rows), "LAN witness does not strictly enclose a sampler cut")
    preceding, following = rows[left], rows[right]
    old_lo, old_hi = cut["client_ns_bounds"]
    lo = max(old_lo, preceding["client_before_ns"])
    hi = min(old_hi, following["client_after_ns"])
    require(lo < hi, "LAN and original client-clock bounds are disjoint at a sampler cut")
    return {**cut, "client_ns_bounds": [lo, hi],
            "lan_preceding_witness": preceding, "lan_following_witness": following}


def check_cross_stream_order(original, rows, times):
    """Reject opposite event orders on the client and server clocks."""
    for ssh in original:
        # Client intervals are ordered within the LAN stream, so the nearest
        # strictly earlier and later server stamps suffice. Clock ties and
        # overlapping client intervals do not establish a reversal.
        earlier = bisect_left(times, ssh["server_ns"]) - 1
        later = bisect_right(times, ssh["server_ns"])
        if earlier >= 0:
            lan = rows[earlier]
            require(lan["client_before_ns"] <= ssh["client_after_ns"],
                    f"LAN witness {lan['seq']} reverses original witness {ssh['seq']} clock order")
        if later < len(rows):
            lan = rows[later]
            require(ssh["client_before_ns"] <= lan["client_after_ns"],
                    f"LAN witness {lan['seq']} reverses original witness {ssh['seq']} clock order")


def recount(profile, trial, pins, verified, start, end):
    evidence = profile.witness.Evidence(trial / "witness", trial)
    spec = profile.load_allocation(pins)
    bound = verified["binding"]
    require(spec.sha256 == bound["allocation_sha256"], "allocation SHA-256 changed before recount")
    group = evidence.object("case/client/group.json")
    arguments = evidence.object("case/arguments.json")
    require(0 not in group["cpus"], "CPU0 is in the client shard layout")
    command = profile.check_bound_group(group, spec, arguments, PurePosixPath("/users/jahnke") / spec.target,
                                        HOSTS["client"].hostname, bound["diagnostic"])
    counts = profile.result_counts(evidence, group, verified["client_measurement_ns_half_open"],
                                   start, end, command)
    for name, info in evidence.fingerprints.items():
        require(info["sha256"] == verified["source_sha256"].get(name.removeprefix("case/")),
                f"{name}: SHA-256 changed before recount")
    require({key: value for key, value in counts.items() if key not in ("minimum", "maximum")}
            == verified["diagnostics"]["reply_counts"], "validated reply cohort changed")
    return counts


def normalization(profile, verified, counts):
    original = dict(zip(("minimum", "maximum"), verified["validated_reply_count_bounds"], strict=True))

    def ranges(numerator):
        return {"original": profile.per_reply(numerator, original),
                "refined": profile.per_reply(numerator, counts)}

    cpu = {role: {"run_ns": item["run_ns"], "cpu_ns_per_validated_reply_bounds": ranges(item["run_ns"])}
           for role, item in verified["cpu_roles"].items()}
    if verified["perf"] is None:
        return cpu, None

    def cycles(item):
        return {"samples": item["samples"], "sampled_cycles": item["sampled_cycles"],
                "sampled_cycles_per_validated_reply_bounds": ranges(item["sampled_cycles"])}

    perf = verified["perf"]
    roles = {}
    for role, item in perf["roles"].items():
        roles[role] = cycles(item)
        for domain in ("user", "nonuser"):
            group = item[domain]
            leaves = [{**{key: leaf[key] for key in ("mode", "dso", "leaf")}, **cycles(leaf)}
                      for leaf in group["leaves"]]
            roles[role][domain] = {**cycles(group), "leaves": leaves}
    return cpu, {"server_ns_open_cut": perf["server_ns_open_cut"],
                 "cycle_period": perf["cycle_period"], "roles": roles}


def refine(summary, trial, client, server, *, allocation, software, nonce, seconds):
    # Keep the network collectors standalone and stdlib-only on the two hosts.
    import profile_window as profile

    source = summary.read_bytes()
    saved = profile.witness.json_object(source, "original profile summary")
    session = Session(saved["trial_id"], nonce, seconds)
    rows, digests = verify_transcripts(session, client, server)

    # Reconstruct the authoritative result using the same independent pins.
    # This also verifies the exact evidence inventory, sampler cuts, and perf
    # and schedstat numerators before any supplemental normalization.
    verified = profile.reduce(trial, allocation=allocation, software=software,
                              server_boot=HOSTS["server"].boot, server_host=HOSTS["server"].hostname,
                              client_host=HOSTS["client"].hostname)
    require(verified["binding"]["target"] == "junction-331446", "wrong allocation target")
    require(verified["source_sha256"] == saved["source_sha256"], "original summary source SHA-256 mismatch")
    require(canonical(verified) == canonical(saved), "original summary disagrees with replayed trial")
    require(verified["clock"] == CLOCK and all(
        verified["boot_ids"][role] == host.boot
        and profile.hostname(verified["clock_identities"][role]["hostname"]) == host.hostname
        and verified["clock_identities"][role]["time_namespace"] == TIME_NAMESPACE
        for role, host in HOSTS.items()), "original clock identity disagrees with LAN witnesses")

    original_cuts = [verified["start_cut"], verified["end_cut"]]
    times = [row["server_ns"] for row in rows]
    cuts = [intersect_cut(cut, rows, times) for cut in original_cuts]

    evidence = profile.witness.Evidence(trial / "witness", trial)
    name = "collection/witness.jsonl"
    original_rows = list(profile.records(evidence, name))
    require(evidence.fingerprints[name]["sha256"] == verified["source_sha256"]["witness/witness.jsonl"],
            "original witness SHA-256 changed after replay")
    check_cross_stream_order(original_rows, rows, times)

    counts = recount(profile, trial, allocation, verified, *cuts)
    original_min, original_max = verified["validated_reply_count_bounds"]
    require(original_min <= counts["minimum"] <= counts["maximum"] <= original_max,
            "refined reply counts leave the original bounds")
    cpu, perf = normalization(profile, verified, counts)

    def window(bounds, start, end):
        return {"validated_reply_count_bounds": bounds, "validated_reply_count_width": bounds[1] - bounds[0],
                "start_cut": start, "end_cut": end,
                "client_cut_width_ns": [cut["client_ns_bounds"][1] - cut["client_ns_bounds"][0]
                                        for cut in (start, end)]}

    return {"version": 1, "trial_id": session.case, "nonce": session.nonce, "clock": CLOCK,
            "lan_witness_count": len(rows), "lan_witness_period_ns": PERIOD_NS,
            "original_summary_sha256": hashlib.sha256(source).hexdigest(), "transcript_sha256": digests,
            "source_sha256": verified["source_sha256"], "binding": verified["binding"],
            "client_measurement_ns_half_open": verified["client_measurement_ns_half_open"],
            "covered_seconds_bounds": verified["covered_seconds_bounds"], "cpu_roles": cpu, "perf": perf,
            "original": window([original_min, original_max], *original_cuts),
            "refined": window([counts["minimum"], counts["maximum"]], *cuts)}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    modes = parser.add_subparsers(dest="mode", required=True)
    for role in ("server", "client"):
        mode = modes.add_parser(role, help=f"collect the {role} JSONL transcript on allocation 331446")
        mode.add_argument("--case", required=True, help="trial ID from arguments.json")
    offline = modes.add_parser("refine", help="verify a physical trial and refine only its reply denominator")
    offline.add_argument("summary", type=Path, help="precomputed profile_window JSON")
    offline.add_argument("trial", type=Path, help="original physical trial directory")
    offline.add_argument("client", type=Path, help="client JSONL transcript")
    offline.add_argument("server", type=Path, help="server JSONL transcript")
    offline.add_argument("--allocation", required=True, type=Path, help="original independent allocation pin file")
    offline.add_argument("--software", required=True, type=Path, help="original independent software pin file")
    for mode in modes.choices.values():
        mode.add_argument("--nonce", required=True, help="same fresh 32 lowercase hex digits for both roles")
        mode.add_argument("--seconds", type=int, default=40, help="recording seconds, 1..40 (default 40)")
        mode.add_argument("--output", required=True, type=Path, help="new transcript or refinement file")
    args = parser.parse_args()
    try:
        if args.mode == "refine":
            result = refine(args.summary, args.trial, args.client, args.server, allocation=args.allocation,
                            software=args.software, nonce=args.nonce, seconds=args.seconds)
            from profile_window import witness
            witness.write_json(args.output, result)
        else:
            collect(args.mode, Session(args.case, args.nonce, args.seconds), args.output)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ImportError) as exc:
        parser.exit(2, f"lan_witness: {exc}\n")


if __name__ == "__main__":
    main()

"""Reconstruct scheduled ASCII command ends from captured wait_recv records."""

from array import array
from bisect import bisect_left, bisect_right
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass, field
from heapq import merge
from io import StringIO
from ipaddress import IPv4Address
from operator import itemgetter
from os import fstat
from pathlib import Path
import re
from struct import Struct


_HEADER = Struct("<8sIIIIQ")
_RECORD = Struct("<QIHHB7x")
_MAGIC = b"MCUSR1\0\0"
# Commands have a 20-byte key and SET has a two-byte lowercase hex value.
_COMMAND_BYTES = (len(b"get " + b"k" * 20 + b"\r\n"),
                  len(b"set " + b"k" * 20 + b" 0 0 2\r\nff\r\n"))
_WAIT_CAP = 8
_TRACE_MARKER = "junction_wait_recv trace"
_TRACE_FIELDS = re.compile(
    r"\s+worker=([0-9]+) wait=([0-9]+) cookie=([0-9]+) peer=(\S+)"
    r" peer_port=([0-9]+) result=(-?[0-9]+) stream_end=([0-9]+)\s*"
)


def _shard_records(plan, count, shard, shards, connections):
    for _ in range(count):
        due, ordinal, conn, key, op = _RECORD.unpack(plan.read(_RECORD.size))
        if conn >= connections or conn % shards != shard or key >= 4096 or op > 1:
            raise ValueError(f"{plan.name}: invalid schedule record {ordinal}")
        yield ordinal, due, conn, op


def _load_schedule(folder):
    paths = list(Path(folder).glob("shard-*.bin"))
    if not paths:
        raise ValueError("no MCUSR1 schedule shards")

    with ExitStack() as files:
        layout = None
        shard_ids = set()
        records = []
        for path in paths:
            plan = files.enter_context(path.open("rb"))
            header = plan.read(_HEADER.size)
            if len(header) != _HEADER.size:
                raise ValueError(f"{path}: short schedule header")
            magic, shard, shards, connections, count, end_ns = _HEADER.unpack(header)
            if (magic != _MAGIC or shards != len(paths) or shard >= shards
                    or shard in shard_ids or path.name != f"shard-{shard}.bin"
                    or not 1 <= connections <= 65536 or end_ns == 0):
                raise ValueError(f"{path}: invalid schedule header")
            if layout is None:
                layout = connections, end_ns
            elif layout != (connections, end_ns):
                raise ValueError(f"{path}: inconsistent schedule layout")
            if fstat(plan.fileno()).st_size != _HEADER.size + count * _RECORD.size:
                raise ValueError(f"{path}: schedule size does not match header")
            shard_ids.add(shard)
            records.append(_shard_records(plan, count, shard, shards, connections))

        ends = [array("Q") for _ in range(connections)]
        intended = [array("Q") for _ in range(connections)]
        previous_due = 0
        # Merge only across shards. Each shard must already be in record order.
        for expected, row in enumerate(merge(*records, key=itemgetter(0))):
            ordinal, due, conn, op = row
            if ordinal != expected or not previous_due <= due < end_ns:
                raise ValueError(f"invalid schedule order or intended time at ordinal {ordinal}")
            previous_due = due
            byte_ends = ends[conn]
            byte_ends.append((byte_ends[-1] if byte_ends else 0) + _COMMAND_BYTES[op])
            intended[conn].append(due)
    return ends, intended, end_ns


def _peer_map(peers, connections):
    by_peer = {}
    seen_connections = set()
    for row in peers:
        conn, ip, port = row["conn"], row["ip"], row["port"]
        if (type(conn) is not int or not 0 <= conn < connections
                or type(port) is not int or not 1 <= port <= 65535
                or not isinstance(ip, str)):
            raise ValueError(f"invalid established peer: {row!r}")
        peer = (str(IPv4Address(ip)), port)
        if peer in by_peer or conn in seen_connections:
            raise ValueError(f"ambiguous established peer: {row!r}")
        by_peer[peer] = conn
        seen_connections.add(conn)
    if len(seen_connections) != connections:
        raise ValueError(f"incomplete established peer map: mapped {len(seen_connections)} "
                         f"of {connections} scheduled connections")
    return by_peer


@dataclass
class _Wait:
    number: int
    peers: set = field(default_factory=set)
    matched: int = 0
    positive: int = 0
    commands: int = 0
    complete_peers: int = 0

    def boundary(self):
        return {"wait": self.number, "records": len(self.peers),
                "may_be_partial": len(self.peers) < _WAIT_CAP}


def decode(folder, peers, log_text, warmup_ns):
    """Join MCUSR1 shards, established peers, and complete trace lines.

    Histograms describe captured waits with positive scheduled-peer records,
    including boundary waits. The cap counts all observed slots in a wait with
    a scheduled peer, including terminal records and unrelated sockets.
    The first and last logged waits per worker may be partial unless all eight
    slots are visible. A caller with capture-boundary evidence can disclose or
    exclude a clipped final wait. Waits that emit no records are unobservable.

    Command ends in (stream_start, stream_end] are attributed to a receive.
    Coverage is by intended arrival in [warmup_ns, schedule_end_ns) or before
    warmup_ns. The trace supplies receive intervals, without parser timestamps.
    Each scheduled connection requires an established peer mapping. Prefix and
    suffix totals use observed stream offsets. Streams without a trace record
    are reported by count and total scheduled bytes.
    """
    ends, intended, end_ns = _load_schedule(folder)
    if type(warmup_ns) is not int or not 0 <= warmup_ns <= end_ns:
        raise ValueError("warmup_ns is outside the schedule")
    by_peer = _peer_map(peers, len(ends))
    stream_sizes = [byte_ends[-1] if byte_ends else 0 for byte_ends in ends]
    warmup_counts = [bisect_left(times, warmup_ns) for times in intended]
    scheduled = sum(map(len, ends))
    scheduled_warmup = sum(warmup_counts)
    scheduled_measured = scheduled - scheduled_warmup

    cookie_by_conn = {}
    peer_by_cookie = {}
    terminal_cookies = set()
    first_offsets = {}
    last_offsets = {}
    first_waits = {}
    active_waits = {}
    sockets_hist = Counter()
    commands_hist = Counter()
    complete_peer_hist = Counter()
    earliest = latest = None
    waits_at_cap = positive_waits_at_cap = 0
    commands = measured_commands = positive_records = 0

    def finish(wait):
        nonlocal waits_at_cap, positive_waits_at_cap
        at_cap = len(wait.peers) == _WAIT_CAP
        if wait.matched and at_cap:
            waits_at_cap += 1
        if wait.positive:
            sockets_hist[str(wait.positive)] += 1
            commands_hist[str(wait.commands)] += 1
            complete_peer_hist[str(wait.complete_peers)] += 1
            positive_waits_at_cap += at_cap

    for line_number, line in enumerate(StringIO(log_text), 1):
        _, marker, fields = line.partition(_TRACE_MARKER)
        if not marker:
            continue
        match = _TRACE_FIELDS.fullmatch(fields)
        if match is None:
            raise ValueError(f"trace line {line_number}: malformed wait record")
        worker, number, cookie, ip, port, result, end = match.groups()
        worker, number, cookie = int(worker), int(number), int(cookie)
        port = int(port)
        if not 1 <= port <= 65535:
            raise ValueError(f"trace line {line_number}: invalid peer port")
        try:
            peer = (str(IPv4Address(ip)), port)
        except ValueError as exc:
            raise ValueError(f"trace line {line_number}: invalid peer IPv4 address") from exc
        if cookie >= 2**64 or peer_by_cookie.setdefault(cookie, peer) != peer:
            raise ValueError(f"trace line {line_number}: inconsistent generation cookie")
        result, end = int(result), int(end)
        if not -(2**63) <= result < 2**63 or not max(result, 0) <= end < 2**64:
            raise ValueError(f"trace line {line_number}: invalid signed result or unsigned stream interval")

        wait = active_waits.get(worker)
        if wait is None or number != wait.number:
            if wait is not None:
                if number < wait.number:
                    raise ValueError(f"trace line {line_number}: out-of-order wait")
                finish(wait)
            wait = active_waits[worker] = _Wait(number)
            first_waits.setdefault(worker, wait)
        if peer in wait.peers or len(wait.peers) == _WAIT_CAP:
            raise ValueError(f"trace line {line_number}: duplicate socket or wait exceeds cap")
        wait.peers.add(peer)

        conn = by_peer.get(peer)
        if conn is None:
            continue
        if cookie_by_conn.setdefault(conn, cookie) != cookie:
            raise ValueError(f"trace line {line_number}: inconsistent generation cookie")
        if cookie in terminal_cookies:
            raise ValueError(f"trace line {line_number}: record after terminal receive")
        wait.matched += 1

        byte_ends = ends[conn]
        start = end - max(result, 0)
        if result < -(2**63) or not 0 <= start <= end <= stream_sizes[conn]:
            raise ValueError(f"trace line {line_number}: receive outside scheduled stream")
        if conn not in last_offsets:
            first_offsets[conn] = start
        elif start != last_offsets[conn]:
            raise ValueError(f"trace line {line_number}: discontinuous receive stream")
        last_offsets[conn] = end
        if result <= 0:
            terminal_cookies.add(cookie)
            continue

        first = bisect_right(byte_ends, start)
        last = bisect_right(byte_ends, end, lo=first)
        complete = last - first
        wait.positive += 1
        wait.commands += complete
        if complete:
            wait.complete_peers += 1
            left, right = intended[conn][first], intended[conn][last-1]
            earliest = left if earliest is None else min(earliest, left)
            latest = right if latest is None else max(latest, right)
        positive_records += 1
        commands += complete
        measured_commands += max(0, last - max(first, warmup_counts[conn]))

    for wait in active_waits.values():
        finish(wait)

    uncaptured_suffix_bytes = sum(
        stream_sizes[conn] - end for conn, end in last_offsets.items()
    )
    unobserved_scheduled_bytes = sum(
        size for conn, size in enumerate(stream_sizes) if conn not in last_offsets
    )
    return {
        "waits": sum(sockets_hist.values()),
        "waits_at_cap": waits_at_cap,
        "positive_waits_at_cap": positive_waits_at_cap,
        "positive_socket_hist": dict(sockets_hist),
        "complete_command_hist": dict(commands_hist),
        "positive_records": positive_records,
        "complete_command_peer_hist": dict(complete_peer_hist),
        "captured_command_intended_ns": [earliest, latest],
        "commands": commands,
        "warmup_commands": commands - measured_commands,
        "measured_commands": measured_commands,
        "scheduled_commands": scheduled,
        "scheduled_warmup_commands": scheduled_warmup,
        "scheduled_measured_commands": scheduled_measured,
        "measured_coverage": (measured_commands / scheduled_measured
                              if scheduled_measured else None),
        "capture": {
            "workers": {str(worker): {"first_wait": first_waits[worker].boundary(),
                                      "last_wait": last_wait.boundary()}
                        for worker, last_wait in active_waits.items()},
            "missing_prefix_bytes": sum(first_offsets.values()),
            "uncaptured_suffix_bytes": uncaptured_suffix_bytes,
            "unobserved_streams": len(ends) - len(last_offsets),
            "unobserved_scheduled_bytes": unobserved_scheduled_bytes,
            "streams": {str(conn): {"first_offset": start, "last_offset": last_offsets[conn],
                                    "scheduled_bytes": stream_sizes[conn]}
                        for conn, start in first_offsets.items()},
        },
    }

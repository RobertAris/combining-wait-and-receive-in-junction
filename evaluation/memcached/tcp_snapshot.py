"""Decode one-line IPv4 TCP sender snapshots from Linux ss."""

import math
import re
from ipaddress import IPv4Address


_DESTINATION = "10.10.1.1:44251"
_FIELDS = {"users", "ino", "retrans", "backoff", "rto"}
_UNSIGNED = re.compile(r"[0-9]+")
_OWNER = re.compile(r'\(\("usr_client",pid=([0-9]+),fd=[0-9]+\)\)')
_RETRANS = re.compile(r"([0-9]+)/([0-9]+)")
_RTO = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _unsigned(value, field):
    if not _UNSIGNED.fullmatch(value):
        raise ValueError(f"invalid {field}")
    return int(value)


def _parse_row(columns, source):
    if len(columns) < 4:
        raise ValueError("missing queue or endpoint columns")
    recvq, sendq, local, peer, *tokens = columns
    _unsigned(recvq, "Recv-Q")
    sendq = _unsigned(sendq, "Send-Q")

    local_address, _, local_port = local.rpartition(":")
    if local_address != source or peer != _DESTINATION:
        raise ValueError("unexpected socket endpoints")
    port = _unsigned(local_port, "local port")
    if not 1 <= port <= 65535:
        raise ValueError("local port outside 1–65535")

    fields = {}
    for token in tokens:
        key, _, value = token.partition(":")
        if key not in _FIELDS:
            prefix = re.match(r"[A-Za-z_][A-Za-z0-9_]*", token)
            if prefix and prefix.group() in _FIELDS:
                raise ValueError(f"invalid separator for {prefix.group()} field")
            continue
        if key in fields:
            raise ValueError(f"duplicate {key} field")
        if not value:
            raise ValueError(f"missing {key} value")
        fields[key] = value

    for key in ("users", "ino", "rto"):
        if key not in fields:
            raise ValueError(f"missing {key} field")

    owner = _OWNER.fullmatch(fields["users"])
    if owner is None:
        raise ValueError("expected a single usr_client owner")
    pid = int(owner[1])
    if pid == 0:
        raise ValueError("PID must be positive")
    inode = _unsigned(fields["ino"], "inode")
    if inode == 0:
        raise ValueError("inode must be positive")

    retrans = _RETRANS.fullmatch(fields.get("retrans", "0/0"))
    if retrans is None:
        raise ValueError("invalid retrans counters")
    backoff = _unsigned(fields.get("backoff", "0"), "backoff")

    rto = fields["rto"]
    if not _RTO.fullmatch(rto):
        raise ValueError("invalid rto")
    rto_ms = float(rto)
    if not math.isfinite(rto_ms) or rto_ms <= 0:
        raise ValueError("rto must be positive and finite")

    return port, {
        "inode": inode,
        "pid": pid,
        "sendq": sendq,
        "retrans_out": int(retrans[1]),
        "total_retrans": int(retrans[2]),
        "backoff": backoff,
        "rto_ms": rto_ms,
    }


def parse_snapshot(text, source):
    """Return validated TCP stats by local port or raise ValueError for a bad row."""
    IPv4Address(source)
    rows = {}
    inodes = set()
    for line_number, line in enumerate(text.splitlines(), start=1):
        columns = line.split()
        if not columns:
            continue
        try:
            port, row = _parse_row(columns, source)
            if port in rows:
                raise ValueError(f"duplicate local port {port}")
            if row["inode"] in inodes:
                raise ValueError(f"duplicate inode {row['inode']}")
        except ValueError as error:
            raise ValueError(f"ss line {line_number}: {error}") from error
        rows[port] = row
        inodes.add(row["inode"])
    return rows

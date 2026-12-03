"""Verify one endpoint's synthetic Memcached capture against mc_probe.c results.

    python3 packet_timing.py CAPTURE.pcap RAW.csv NEW_OUTPUT.csv [--port 43091]

Output header (one row per input ordinal, including predecessor rows):
ordinal,cycle,arm,position,conn,offset_ns,key,intended_ns,release_ns,write_ns,completion_ns,status,client_port,request_pcap_ns,reply_pcap_ns,duration_ns,timing_status,request_pcap_record,reply_pcap_record,request_same_packet,reply_same_packet,request_retransmissions,reply_retransmissions

For each direction, a frame's visibility time is the maximum of the earliest
observed timestamp of each byte from the SYN sequence base through that frame.
The pcap times are Unix epoch ns. One-based pcap record numbers break timestamp
ties and identify the packet that completes each prefix. Same-packet flags are
1 when that record completes multiple measured prefixes in the same direction,
even if it fills an earlier hole. Retransmission counts are numbers of captured
payload records that repeat at least one byte of that frame in this ordering.
Overlap can reflect capture duplication as well as TCP retransmission.

Duration is signed reply minus request, with timing_status positive, coincident
or negative. Coincident timestamps leave the ordering unresolved at the capture's
resolution. Raw application timestamps retain their original monotonic clock.
Analyze each endpoint separately. Software capture resolution, clock behavior,
offloads and capture drops limit inference. Byte coverage cannot reveal a lost
earlier copy if a later record supplies the same bytes. These spans describe
capture visibility and provide no cross-host clock alignment or attribution.

Accepts Ethernet classic pcap v2.4, either byte order and micro/ns resolution,
with up to two VLAN tags. Captures declaring a nonzero Ethernet FCS length are
rejected. Only TCP between 10.10.1.2 and 10.10.1.1 on service port 43091 is
reassembled. The optional --port argument accepts only 43091.
Matching frames must be whole. Pair TCP fragments whose
service port cannot be determined are rejected. TCP checksums may be offloaded.
Each client port needs both SYN bases and supports one connection incarnation,
with sequence spans much smaller than half the TCP sequence space. Supported
stats controls have complete ASCII stats/settings/items/slabs exchanges and may
end with quit.
Limits are 100,000 CSV rows, 1 MiB per pcap record, 1 GiB and 1,000,000 records per
capture, 32 in-scope connections and 64 MiB of in-scope payload (including copies).
Stream extents are bounded by the CSV-derived wire sizes and the stats allowance.
The verified CSV is published with a same-directory hard link to a new path.
"""

import argparse
from array import array
from collections import Counter
import csv
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import struct
import tempfile
from typing import NamedTuple, Optional


RAW_HEADER = (
    "ordinal", "cycle", "arm", "position", "conn", "offset_ns", "key",
    "intended_ns", "release_ns", "write_ns", "completion_ns", "status",
)
OUTPUT_HEADER = RAW_HEADER + (
    "client_port", "request_pcap_ns", "reply_pcap_ns", "duration_ns",
    "timing_status", "request_pcap_record", "reply_pcap_record",
    "request_same_packet", "reply_same_packet", "request_retransmissions",
    "reply_retransmissions",
)
MAX_ROWS = 100_000
MAX_CSV_LINE = 512
MAX_RECORD_BYTES = 1 << 20
MAX_CAPTURE_BYTES = 1 << 30
MAX_RECORDS = 1_000_000
MAX_FLOWS = 32
MAX_CAPTURE_PAYLOAD = 64 << 20
MAX_STATS_BYTES = 64 << 10  # Per direction, across a stats-only connection.
SEQ_MASK = (1 << 32) - 1
UINT64_MAX = (1 << 64) - 1
FIN, SYN, RST, ACK = 0x01, 0x02, 0x04, 0x10
CLIENT, SERVER = b"\x0a\x0a\x01\x02", b"\x0a\x0a\x01\x01"
SERVICE_PORT = 43091
VLAN_TYPES = (0x8100, 0x88A8, 0x9100)
PCAP_FORMATS = {
    b"\xd4\xc3\xb2\xa1": ("<", 1000),  # ns per timestamp fraction unit
    b"\xa1\xb2\xc3\xd4": (">", 1000),
    b"\x4d\x3c\xb2\xa1": ("<", 1),
    b"\xa1\xb2\x3c\x4d": (">", 1),
}

# Wire formats and payload alphabet from build_wire_keys() and store_key().
PAYLOAD = [bytes((65 + key % 26,)) * 64 for key in range(64)]
GET = [f"get k{key:02d}\r\n".encode("ascii") for key in range(64)]
VALUE = [
    f"VALUE k{key:02d} 0 64\r\n".encode("ascii") + data + b"\r\nEND\r\n"
    for key, data in enumerate(PAYLOAD)
]
PREFILL = (
    b"".join(
        f"set k{key:02d} 0 0 64\r\n".encode("ascii") + data + b"\r\n"
        for key, data in enumerate(PAYLOAD)
    ),
    b"STORED\r\n" * 64,
)
FRAME_SIZES = (len(GET[0]), len(VALUE[0]))
STATS_COMMAND = re.compile(rb"stats(?: (?:settings|items|slabs))?\r\n")
STAT_LINE = re.compile(rb"STAT [!-~]+ [ -~]*\r\n")


class InvalidInput(ValueError):
    pass


class Row(NamedTuple):
    fields: list
    conn: int
    key: int


def csv_line(source):
    line = source.readline(MAX_CSV_LINE + 1)
    if len(line) > MAX_CSV_LINE:
        raise InvalidInput("raw CSV line exceeds size limit")
    if not line:
        return None
    return next(csv.reader([line.decode("ascii")], strict=True))


def uint64(text):
    if len(text) > 20 or not text.isdecimal():
        raise InvalidInput("invalid unsigned integer")
    number = int(text)
    if number > UINT64_MAX:
        raise InvalidInput("invalid unsigned integer")
    return number


def read_rows(path):
    rows = []
    last_offset = 0
    last_write, last_completion = [0, 0], [0, 0]
    origin = None
    with open(path, "rb") as source:
        if tuple(csv_line(source) or ()) != RAW_HEADER:
            raise InvalidInput("raw CSV header differs from mc_probe.c")
        while True:
            ordinal = len(rows)
            try:
                fields = csv_line(source)
                if fields is None:
                    break
                if ordinal >= MAX_ROWS or len(fields) != len(RAW_HEADER):
                    raise InvalidInput("row limit exceeded or wrong number of columns")
                number, cycle, arm, position, conn, offset, key = fields[:7]
                intended, release, write, completion = map(uint64, fields[7:11])
                if uint64(number) != ordinal:
                    raise InvalidInput("ordinals must be in order starting at zero")
                uint64(cycle)
                if arm not in ("A", "B", "C") or position not in "-1 0 1 2 3 4 5 6 7 8".split():
                    raise InvalidInput("invalid arm or position")
                conn, offset, key = map(uint64, (conn, offset, key))
                if conn >= 2 or key >= len(GET) or offset < last_offset:
                    raise InvalidInput("invalid connection, key or decreasing schedule offset")
                if fields[11] != "ok":
                    raise InvalidInput("probe did not succeed")
                t0 = intended - offset
                if (t0 <= 0 or (origin is not None and t0 != origin)
                        or not intended <= release <= write <= completion
                        or release < last_write[conn] or completion < last_completion[conn]):
                    raise InvalidInput("invalid application timestamp order or schedule origin")
            except (InvalidInput, UnicodeError, csv.Error) as exc:
                raise InvalidInput(f"raw CSV ordinal {ordinal}: {exc}") from exc
            last_offset, origin = offset, t0
            last_write[conn], last_completion[conn] = write, completion
            rows.append(Row(fields, conn, key))
    if {row.conn for row in rows} != {0, 1}:
        raise InvalidInput("raw CSV must have measured rows on both connections")
    return rows


class Packet(NamedTuple):
    client_port: int
    direction: int  # 0: request, 1: reply
    seq: int
    ack: int
    flags: int
    payload: bytes


def decode(frame, original_size, service_port=SERVICE_PORT):
    if len(frame) < 14:
        raise InvalidInput("truncated Ethernet header")
    ethertype = struct.unpack_from("!H", frame, 12)[0]
    ip = 14
    for _ in range(2):
        if ethertype not in VLAN_TYPES:
            break
        if len(frame) < ip + 4:
            raise InvalidInput("truncated VLAN header")
        ethertype = struct.unpack_from("!H", frame, ip + 2)[0]
        ip += 4
    if ethertype in VLAN_TYPES:
        raise InvalidInput("too many VLAN tags to classify the frame")
    if ethertype != 0x0800:
        return None
    if len(frame) < ip + 20:
        raise InvalidInput("truncated IPv4 header")
    if frame[ip + 9] != 6:
        return None
    source, dest = frame[ip + 12:ip + 16], frame[ip + 16:ip + 20]
    if (source, dest) == (CLIENT, SERVER):
        direction = 0
    elif (source, dest) == (SERVER, CLIENT):
        direction = 1
    else:
        return None

    ip_size = (frame[ip] & 15) * 4
    if frame[ip] >> 4 != 4 or ip_size < 20:
        raise InvalidInput("bad IPv4 header for endpoint pair")
    total, fragment = struct.unpack_from("!H2xH", frame, ip + 2)
    if fragment & 0x1FFF:
        raise InvalidInput("noninitial IPv4 TCP fragment for endpoint pair")
    tcp = ip + ip_size
    if len(frame) < tcp + 4 or total < ip_size + 4:
        raise InvalidInput("missing TCP ports for endpoint pair")
    ports = struct.unpack_from("!HH", frame, tcp)
    if ports[1 - direction] != service_port:
        return None
    if fragment & 0x2000:
        raise InvalidInput("fragmented IPv4 TCP on the measured port")
    if len(frame) < original_size or ip + total > len(frame) or total < ip_size + 20:
        raise InvalidInput("truncated measured IPv4/TCP frame")
    tcp_size = (frame[tcp + 12] >> 4) * 4
    if tcp_size < 20 or ip_size + tcp_size > total:
        raise InvalidInput("invalid measured TCP header length")
    seq, ack = struct.unpack_from("!II", frame, tcp + 4)
    return Packet(ports[direction], direction, seq, ack, frame[tcp + 13],
                  frame[tcp + tcp_size:ip + total])


class Segment(NamedTuple):
    timestamp: int
    record: int
    seq: int
    data: bytes


@dataclass
class Stream:
    syn: Optional[tuple] = None
    fin: Optional[int] = None
    segments: list = field(default_factory=list)


@dataclass
class Flow:
    streams: tuple = field(default_factory=lambda: (Stream(), Stream()))
    closing: bool = False

    def observe(self, packet, timestamp, record):
        stream = self.streams[packet.direction]
        flags = packet.flags
        if flags & SYN:
            if (flags & (FIN | RST) or packet.payload
                    or bool(flags & ACK) != bool(packet.direction)):
                raise InvalidInput("unexpected SYN flags or SYN payload")
            syn = (packet.seq, packet.ack if packet.direction else None)
            if self.closing or (stream.syn is not None and stream.syn != syn):
                raise InvalidInput("ambiguous SYN or reused TCP client port")
            stream.syn = syn
            return
        if packet.payload:
            if not flags & ACK or flags & RST:
                raise InvalidInput("unexpected flags on TCP payload")
            stream.segments.append(Segment(timestamp, record, packet.seq, packet.payload))
        if flags & FIN:
            fin = (packet.seq + len(packet.payload)) & SEQ_MASK
            if stream.fin is not None and stream.fin != fin:
                raise InvalidInput("conflicting FIN sequence numbers")
            stream.fin = fin
        if flags & (FIN | RST):
            self.closing = True


def read_capture(path, service_port=SERVICE_PORT, on_packet=None):
    flows = {}
    with open(path, "rb") as source:
        header = source.read(24)
        if len(header) != 24 or header[:4] not in PCAP_FORMATS:
            raise InvalidInput("expected a complete classic pcap header")
        endian, scale = PCAP_FORMATS[header[:4]]
        major, minor, snaplen, linktype = struct.unpack_from(endian + "HH8xII", header, 4)
        if (major, minor) != (2, 4) or linktype & 0xFFFF != 1 or not snaplen:
            raise InvalidInput("expected classic pcap v2.4 with an Ethernet link type")
        # The top four bits encode the FCS length in 16-bit words.
        if linktype >> 28:
            raise InvalidInput("classic pcap declares a nonzero Ethernet FCS length")
        record_header = struct.Struct(endian + "IIII")
        total_bytes, payload_bytes = 24, 0
        record = 0
        while True:
            header = source.read(record_header.size)
            if not header:
                break
            record += 1
            try:
                if len(header) != record_header.size:
                    raise InvalidInput("truncated pcap record header")
                sec, fraction, captured, original = record_header.unpack(header)
                total_bytes += record_header.size + captured
                if record > MAX_RECORDS or total_bytes > MAX_CAPTURE_BYTES:
                    raise InvalidInput("capture exceeds record or byte limit")
                if fraction * scale >= 1_000_000_000:
                    raise InvalidInput("invalid timestamp fraction")
                if not 0 < captured <= min(snaplen, original, MAX_RECORD_BYTES):
                    raise InvalidInput("invalid pcap record length")
                frame = source.read(captured)
                if len(frame) != captured:
                    raise InvalidInput("truncated pcap record data")
                packet = decode(frame, original, service_port)
                if packet is None:
                    continue
                if not packet.client_port:
                    raise InvalidInput("invalid TCP client port")
                payload_bytes += len(packet.payload)
                if payload_bytes > MAX_CAPTURE_PAYLOAD:
                    raise InvalidInput("capture exceeds in-scope payload limit")
                if packet.client_port not in flows:
                    if len(flows) >= MAX_FLOWS:
                        raise InvalidInput("too many in-scope TCP connections")
                    flows[packet.client_port] = Flow()
                timestamp = sec * 1_000_000_000 + fraction * scale
                flows[packet.client_port].observe(packet, timestamp, record)
                if on_packet is not None:
                    on_packet(packet, timestamp, record)
            except InvalidInput as exc:
                raise InvalidInput(f"pcap record {record}: {exc}") from exc
    return flows


class Reassembled(NamedTuple):
    data: bytearray
    first_seen: array
    segments: list


def reassemble(stream, limit):
    base = (stream.syn[0] + 1) & SEQ_MASK
    extent = 0
    segments = []
    stream.segments.sort(key=lambda segment: (segment.timestamp, segment.record))
    for segment in stream.segments:
        start = (segment.seq - base) & SEQ_MASK
        end = start + len(segment.data)
        if end > limit:
            raise InvalidInput(f"TCP sequence span [{start}, {end}) exceeds limit {limit}")
        extent = max(extent, end)
        segments.append((start, end, segment.timestamp, segment.record))
    if stream.fin is not None and ((stream.fin - base) & SEQ_MASK) != extent:
        raise InvalidInput("TCP FIN indicates a missing tail or payload past FIN")

    data = bytearray(extent)
    # Zero marks a hole. Other values index segments in timestamp/record order.
    first_seen = array("I", [0]) * extent
    for number, ((start, _, _, record), segment) in enumerate(zip(segments, stream.segments), 1):
        for offset, value in enumerate(segment.data, start):
            if not first_seen[offset]:
                data[offset] = value
                first_seen[offset] = number
            elif data[offset] != value:
                raise InvalidInput(f"conflicting retransmission at byte {offset}, record {record}")
    if 0 in first_seen:
        raise InvalidInput(f"TCP stream has a hole at byte {first_seen.index(0)}")
    return Reassembled(data, first_seen, segments)


def stats_only(request, reply):
    if not request or max(len(request), len(reply)) > MAX_STATS_BYTES:
        return False
    start = replies = 0
    while start < len(request):
        if start and request.startswith(b"quit\r\n", start):
            return start + len(b"quit\r\n") == len(request) and replies == len(reply)
        command = STATS_COMMAND.match(request, start)
        if not command:
            return False
        start = command.end()
        while True:
            stat = STAT_LINE.match(reply, replies)
            if not stat:
                break
            replies = stat.end()
        if not reply.startswith(b"END\r\n", replies):
            return False
        replies += len(b"END\r\n")
    return replies == len(reply)


def verify_wire(actual, expected):
    if actual == expected:
        return
    for index, (seen, wanted) in enumerate(zip(actual, expected)):
        if seen != wanted:
            raise InvalidInput(f"wire byte mismatch at byte {index} (0x{seen:02x} != 0x{wanted:02x})")
    raise InvalidInput(f"wire length mismatch: captured {len(actual)}, expected {len(expected)}")


def verify_flows(flows, rows):
    keys = [[row.key for row in rows if row.conn == conn] for conn in range(2)]
    expected = [
        tuple((prefill if conn == 0 else b"") + b"".join(frames[key] for key in keys[conn])
              for prefill, frames in zip(PREFILL, (GET, VALUE)))
        for conn in range(2)
    ]
    limits = [max(MAX_STATS_BYTES, len(expected[0][d]), len(expected[1][d])) for d in range(2)]
    measured = {}
    for port, flow in flows.items():
        client, server = flow.streams
        if client.syn is None or server.syn is None:
            raise InvalidInput(f"client port {port}: missing SYN or SYN-ACK")
        if server.syn[1] != ((client.syn[0] + 1) & SEQ_MASK):
            raise InvalidInput(f"client port {port}: SYN-ACK does not acknowledge the client SYN")
        streams = []
        for direction, stream in enumerate(flow.streams):
            try:
                streams.append(reassemble(stream, limits[direction]))
            except InvalidInput as exc:
                raise InvalidInput(f"client port {port} direction {direction}: {exc}") from exc
        request, reply = (stream.data for stream in streams)
        if stats_only(request, reply):
            continue
        if request.startswith(b"set "):
            conn = 0
        elif request.startswith(b"get "):
            conn = 1
        else:
            raise InvalidInput(f"client port {port}: unrecognized probe or stats-only stream")
        for direction, stream in enumerate(streams):
            try:
                verify_wire(stream.data, expected[conn][direction])
            except InvalidInput as exc:
                raise InvalidInput(f"client port {port} conn{conn} direction {direction}: {exc}") from exc
        if conn in measured:
            raise InvalidInput(f"ambiguous mapping: multiple flows match conn{conn}")
        measured[conn] = (port, streams)
    if len(measured) != 2:
        raise InvalidInput("missing measured flow: expected exact conn0 and conn1 streams")
    return measured


def frame_timings(stream, setup_size, frame_size):
    witnesses = []
    start, witness = 0, 0
    for end in range(setup_size + frame_size, len(stream.data) + 1, frame_size):
        witness = max(witness, max(stream.first_seen[start:end]))
        witnesses.append(witness)
        start = end
    shared = Counter(witnesses)

    repeats = [0] * len(witnesses)
    for number, (start, end, _, _) in enumerate(stream.segments, 1):
        first_frame = max(0, (start - setup_size) // frame_size)
        last_frame = (end - 1 - setup_size) // frame_size
        for frame in range(first_frame, last_frame + 1):
            left = max(start, setup_size + frame * frame_size)
            right = min(end, setup_size + (frame + 1) * frame_size)
            if any(stream.first_seen[offset] < number for offset in range(left, right)):
                repeats[frame] += 1

    for witness, repeat in zip(witnesses, repeats):
        _, _, timestamp, record = stream.segments[witness - 1]
        yield timestamp, record, int(shared[witness] > 1), repeat


def output_rows(rows, measured):
    timing = {
        conn: [frame_timings(stream, len(PREFILL[d]) if conn == 0 else 0, FRAME_SIZES[d])
               for d, stream in enumerate(streams)]
        for conn, (_, streams) in measured.items()
    }
    for row in rows:
        (req_ns, req_record, req_same, req_repeats), (rep_ns, rep_record, rep_same, rep_repeats) = (
            next(direction) for direction in timing[row.conn]
        )
        duration = rep_ns - req_ns
        status = "positive" if duration > 0 else "coincident" if duration == 0 else "negative"
        yield (*row.fields, measured[row.conn][0], req_ns, rep_ns, duration, status,
               req_record, rep_record, req_same, rep_same, req_repeats, rep_repeats)


def analyze(capture, raw, output):
    rows = read_rows(raw)
    measured = verify_flows(read_capture(capture), rows)
    output = Path(output)
    with tempfile.TemporaryDirectory(prefix=".packet-timing-", dir=output.parent) as workspace:
        staged = Path(workspace) / "verified.csv"
        with staged.open("w", encoding="ascii", newline="") as dest:
            writer = csv.writer(dest, lineterminator="\n")
            writer.writerow(OUTPUT_HEADER)
            writer.writerows(output_rows(rows, measured))
        os.link(staged, output)  # An existing destination, including a symlink, fails atomically.


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("capture", help="one endpoint's Ethernet classic pcap")
    parser.add_argument("raw", help="validated mc_probe.c raw CSV in ordinal order")
    parser.add_argument("output", help="new output CSV path")
    parser.add_argument("--port", type=int, choices=(SERVICE_PORT,), default=SERVICE_PORT,
                        help="fixed service port (default %(default)s)")
    args = parser.parse_args()
    try:
        analyze(args.capture, args.raw, args.output)
    except (InvalidInput, UnicodeError, csv.Error, OSError) as exc:
        parser.exit(1, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()

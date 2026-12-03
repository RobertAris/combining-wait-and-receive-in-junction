"""Independent offline CLI fixture for the two-flow Memcached diagnostic."""

import csv
from pathlib import Path
import struct
import subprocess
import sys
import tempfile


TOOL = Path(__file__).with_name("packet_timing.py")
RAW_HEADER = "ordinal,cycle,arm,position,conn,offset_ns,key,intended_ns,release_ns,write_ns,completion_ns,status"
EXTRA_HEADER = ("client_port,request_pcap_ns,reply_pcap_ns,duration_ns,timing_status,request_pcap_record,"
                "reply_pcap_record,request_same_packet,reply_same_packet,request_retransmissions,"
                "reply_retransmissions")
CLIENT, SERVER = bytes((10, 10, 1, 2)), bytes((10, 10, 1, 1))
PORT = 43091
P0, P1, CONTROL = 55133, 55001, 55002  # Conn0 need not have the lower port.
EPOCH = 1_787_000_001
MOD = 2 ** 32
SETUP = [b"set k%02d 0 0 64\r\n%s\r\n" % (k, bytes([65 + k % 26]) * 64) for k in range(64)]
STORE_ACK = b"STORED\r\n"


def request(key):
    return b"get k%02d\r\n" % key


def reply(key):
    alphabet = b"ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    return b"VALUE k%02d 0 64\r\n%s\r\nEND\r\n" % (key, alphabet[key % 26:key % 26 + 1] * 64)


RAW_ROWS = [
    (0, 0, "A", -1, 0, 0, 0, 10000, 10000, 10004, 10015, "ok"),
    (1, 0, "A", 0, 1, 5, 7, 10005, 10006, 10010, 10049, "ok"),
    (2, 0, "A", 1, 0, 30, 26, 10030, 10030, 10034, 10050, "ok"),
    (3, 0, "A", 2, 0, 35, 63, 10035, 10035, 10040, 10050, "ok"),
    (4, 0, "A", 3, 1, 70, 52, 10070, 10071, 10074, 10079, "ok"),
    (5, 0, "A", 8, 1, 71, 1, 10071, 10075, 10077, 10090, "ok"),
]


def ethernet_tcp(sport, dport, seq, ack, flags, data=b"", *, reverse=False,
                 vlan=False, options=False, foreign_ip=False):
    source, dest = (SERVER, CLIENT) if reverse else (CLIENT, SERVER)
    if foreign_ip:
        source = bytes((10, 10, 1, 99))
    ip_options = tcp_options = b"\x01\x01\x00\x00" if options else b""
    tcp_size = 20 + len(tcp_options)
    tcp = struct.pack("!HHIIBBHHH", sport, dport, seq % MOD, ack % MOD,
                      (tcp_size // 4) << 4, flags, 4096, 0, 0) + tcp_options + data
    ip_size = 20 + len(ip_options)
    ip = struct.pack("!BBHHHBBH4s4s", 0x40 | (ip_size // 4), 0, ip_size + len(tcp),
                     0, 0x4000, 64, 6, 0, source, dest) + ip_options
    ethernet = bytes(12) + (bytes.fromhex("88a8000181000002") if vlan else b"") + b"\x08\x00"
    return ethernet + ip + tcp


def fixture(*, duplicate=False):
    records = {}

    def flow(client_port, client_isn, server_isn, label):
        def emit(name, time_us, direction, offset, data=b"", flags=0x18, **kwargs):
            if direction:
                source, dest, seq, peer = PORT, client_port, server_isn, client_isn
            else:
                source, dest, seq, peer = client_port, PORT, client_isn, server_isn
            ack = peer + 1 if flags & 0x10 else 0
            records[name] = (time_us, ethernet_tcp(source, dest, seq + 1 + offset, ack,
                                                    flags, data, reverse=direction, **kwargs))

        emit(label + "_syn", 1, 0, -1, flags=0x02, options=True)
        emit(label + "_synack", 2, 1, -1, flags=0x12, options=True)
        emit(label + "_ack", 3, 0, 0, flags=0x10)
        return emit

    records["foreign_ip"] = (0, ethernet_tcp(P0, PORT, 0, 0, 0x18, b"foreign",
                                             foreign_ip=True))
    records["foreign_port"] = (0, ethernet_tcp(P0, PORT - 1, 0, 0, 0x18, b"foreign"))
    records["arp"] = (0, bytes(12) + b"\x08\x06" + bytes(28))
    control = flow(CONTROL, 17, 93, "stats")
    commands = b"stats\r\nstats settings\r\nquit\r\n"
    stats = b"STAT curr_items 64\r\nEND\r\nSTAT maxbytes 67108864\r\nEND\r\n"
    control("stats_req", 6, 0, 0, commands)
    control("stats_rep", 7, 1, 0, stats)
    control("stats_fin", 8, 1, len(stats), flags=0x11)

    setup_size = sum(map(len, SETUP))
    ack_size = len(SETUP) * len(STORE_ACK)
    gsize, vsize = len(request(0)), len(reply(0))
    conn1 = flow(P1, 2000, MOD - 1, "c1")
    # Conn0 wraps inside the measured requests, and its server wraps within setup.
    conn0 = flow(P0, MOD - 1 - setup_size - gsize - 1, MOD - 32, "c0")
    offset = 0
    for key, command in enumerate(SETUP):
        conn0(f"set{key}", 10 + 2 * key, 0, offset, command)
        conn0(f"stored{key}", 11 + 2 * key, 1, key * len(STORE_ACK), STORE_ACK)
        offset += len(command)

    conn0("c0_req0_head", 1010, 0, setup_size, request(0)[:3], vlan=True)
    conn0("c0_req0_end", 1012, 0, setup_size + 3, request(0)[3:])
    conn0("c0_req0_overlap", 1018, 0, setup_size + 2, request(0)[2:6])
    conn0("c0_rep0_head", 1020, 1, ack_size, reply(0)[:33])
    conn0("c0_rep0_end", 1024, 1, ack_size + 30, reply(0)[30:])  # Partial overlap.
    conn0("c0_req12_fill", 1040, 0, setup_size + gsize, request(26)[:2])
    # Earlier timestamp, later record, and higher sequence. Neither the largest
    # sequence nor the last capture record gives the correct visibility time.
    conn0("c0_req12_tail", 1030, 0, setup_size + gsize + 2, request(26)[2:] + request(63))
    conn0("c0_rep1_head", 1047, 1, ack_size + vsize, reply(26)[:18], options=True)
    conn0("c0_rep12_end", 1050, 1, ack_size + vsize + 18, reply(26)[18:] + reply(63))
    conn0("c0_req12_overlap", 1070, 0, setup_size + 2 * gsize - 2,
          request(26)[-2:] + request(63)[:3])
    conn0("c0_req0_duplicate", 2000, 0, setup_size, request(0))
    conn0("c0_fin", 2010, 0, setup_size + 3 * gsize, flags=0x11)

    conn1("c1_req0", 1015, 0, 0, request(7))
    conn1("c1_rep0_tail", 1018, 1, 35, reply(7)[35:])
    conn1("c1_rep0_fill", 1030, 1, 0, reply(7)[:35])
    conn1("c1_rep0_duplicate", 1090, 1, 0, reply(7))
    conn1("c1_req1", 1120, 0, gsize, request(52))
    conn1("c1_rep1", 1105, 1, vsize, reply(52))  # The capture times give a negative span.
    conn1("c1_req2", 1120, 0, 2 * gsize, request(1))  # Same timestamp, separate packet.
    conn1("c1_rep2", 1120, 1, 2 * vsize, reply(1))
    conn1("c1_fin_with_data", 1180, 1, 2 * vsize, reply(1), flags=0x19)
    if duplicate:
        other = flow(P1 + 10, 3000, 6000, "extra")
        other("extra_req", 1020, 0, 0, request(7) + request(52) + request(1))
        other("extra_rep", 1150, 1, 0, reply(7) + reply(52) + reply(1))
    return records


def write_pcap(path, records, endian="<", nano=False, truncated=None, *, linktype=1):
    with path.open("wb") as out:
        out.write(struct.pack(endian + "IHHIIII", 0xA1B23C4D if nano else 0xA1B2C3D4,
                              2, 4, 0, 0, 262144, linktype))
        for name, (time_us, frame) in records.items():
            captured = frame[:-1] if name == truncated else frame
            fraction = time_us * 1000 + 123 if nano else time_us
            out.write(struct.pack(endian + "IIII", EPOCH, fraction, len(captured), len(frame)))
            out.write(captured)


def write_raw(path, rows=RAW_ROWS):
    with path.open("w", newline="", encoding="ascii") as out:
        out.write(RAW_HEADER + "\n")
        csv.writer(out).writerows(rows)


def invoke(pcap, raw, output, port=None):
    command = [sys.executable, str(TOOL), str(pcap), str(raw), str(output)]
    if port is not None:
        command += ["--port", str(port)]
    return subprocess.run(command, capture_output=True, text=True, timeout=10)


def check_valid(pcap, raw, output, endian, nano, port):
    records = fixture()
    write_pcap(pcap, records, endian, nano)
    result = invoke(pcap, raw, output, port)
    assert result.returncode == 0, result.stderr
    with output.open(newline="", encoding="ascii") as inp:
        header, *rows = csv.reader(inp)
    assert ",".join(header) == RAW_HEADER + "," + EXTRA_HEADER
    assert len(rows) == len(RAW_ROWS)
    # Hand-computed witnesses, times, sharing and repeat counts in original ordinal order.
    expected = [
        (P0, "c0_req0_end", "c0_rep0_end", 1012, 1024, 0, 0, 2, 1, "positive"),
        (P1, "c1_req0", "c1_rep0_fill", 1015, 1030, 0, 0, 0, 1, "positive"),
        (P0, "c0_req12_fill", "c0_rep12_end", 1040, 1050, 1, 1, 1, 0, "positive"),
        (P0, "c0_req12_fill", "c0_rep12_end", 1040, 1050, 1, 1, 1, 0, "positive"),
        (P1, "c1_req1", "c1_rep1", 1120, 1105, 0, 0, 0, 0, "negative"),
        (P1, "c1_req2", "c1_rep2", 1120, 1120, 0, 0, 0, 1, "coincident"),
    ]
    record_number = {label: ordinal for ordinal, label in enumerate(records, 1)}
    epoch_ns = EPOCH * 10**9 + (123 if nano else 0)
    for row, original, timing in zip(rows, RAW_ROWS, expected):
        port, request_record, reply_record, req_us, rep_us, shared_req, shared_rep, nreq, nrep, status = timing
        extra = (port, epoch_ns + req_us * 1000, epoch_ns + rep_us * 1000,
                 (rep_us - req_us) * 1000, status, record_number[request_record],
                 record_number[reply_record], shared_req, shared_rep, nreq, nrep)
        assert row == list(map(str, original + extra)), (row, original, extra)
    original_bytes = output.read_bytes()
    assert invoke(pcap, raw, output, port).returncode != 0
    assert output.read_bytes() == original_bytes
    output.unlink()


def rejected(pcap, raw, output, message):
    result = invoke(pcap, raw, output)
    assert result.returncode != 0 and message in result.stderr, result.stderr
    assert not output.exists(), f"published output after {message!r}"


def change_byte(records, name, offset, value):
    time, frame = records[name]
    modified = bytearray(frame)
    modified[offset] = value
    records[name] = time, modified


def check_invalid(pcap, raw, output):
    cases = (
        ("set63", -3, ord("!"), "wire byte mismatch"),
        ("stored42", -3, ord("!"), "wire byte mismatch"),
        ("c1_req1", -3, ord("3"), "wire byte mismatch"),
        ("c1_rep1", -10, ord("!"), "wire byte mismatch"),
        ("c0_req12_overlap", -1, ord("!"), "conflicting retransmission"),
        ("c0_synack", 14 + 24 + 8, 0x55, "SYN-ACK does not acknowledge"),
        ("c0_fin", 14 + 20 + 7, 0x91, "missing tail or payload past FIN"),
        ("c1_rep1", 14 + 20 + 4, 0x40, "sequence span"),
        ("c1_req1", 14 + 6, 0x20, "fragmented IPv4 TCP"),
        ("stats_req", -3, ord("!"), "unrecognized probe or stats-only stream"),
        ("stats_rep", -3, ord("!"), "unrecognized probe or stats-only stream"),
    )
    for name, offset, value, message in cases:
        records = fixture()
        change_byte(records, name, offset, value)
        write_pcap(pcap, records)
        rejected(pcap, raw, output, message)

    for name, message in (("c0_req12_fill", "stream has a hole"),
                          ("c0_syn", "missing SYN or SYN-ACK"),
                          ("c1_synack", "missing SYN or SYN-ACK"),
                          ("c0_rep12_end", "wire length mismatch")):
        records = fixture()
        del records[name]
        write_pcap(pcap, records)
        rejected(pcap, raw, output, message)

    records = fixture()
    records["c0_syn_late"] = (3000, records["c0_syn"][1])
    write_pcap(pcap, records)
    rejected(pcap, raw, output, "reused TCP client port")
    write_pcap(pcap, fixture(duplicate=True))
    rejected(pcap, raw, output, "ambiguous mapping")
    write_pcap(pcap, fixture(), truncated="c0_rep12_end")
    rejected(pcap, raw, output, "truncated measured IPv4/TCP frame")

    # The declared four-byte trailer occupies the last four bytes of this GET.
    # Its IPv4 length still claims the complete request.
    records = {name: (time, frame + bytes(4)) for name, (time, frame) in fixture().items()}
    time, frame = records["c1_req1"]
    records["c1_req1"] = time, frame[:-4]
    write_pcap(pcap, records, linktype=0x24000001)  # Ethernet with FCS length of two words.
    rejected(pcap, raw, output, "nonzero Ethernet FCS length")

    # A later copy may recover byte coverage, but its timestamp determines visibility.
    records = fixture()
    del records["c1_rep0_fill"]
    write_pcap(pcap, records)
    result = invoke(pcap, raw, output)
    assert result.returncode == 0, result.stderr
    with output.open(newline="", encoding="ascii") as inp:
        recovered = list(csv.DictReader(inp))[1]
    assert int(recovered["reply_pcap_ns"]) == EPOCH * 10**9 + 1090 * 1000
    output.unlink()

    write_pcap(pcap, fixture())
    pcap.write_bytes(pcap.read_bytes()[:-1])
    rejected(pcap, raw, output, "truncated pcap record data")

    # A record header that advertises a huge body must fail before reading it.
    pcap.write_bytes(pcap.read_bytes()[:24] + struct.pack("<IIII", EPOCH, 1, 2**31, 2**31))
    rejected(pcap, raw, output, "record or byte limit")
    write_pcap(pcap, fixture())
    for rows, message in (
        ([RAW_ROWS[1], RAW_ROWS[0], *RAW_ROWS[2:]], "ordinals must be in order"),
        ([*RAW_ROWS[:-1], (*RAW_ROWS[-1][:-1], "timeout")], "probe did not succeed"),
        ([*RAW_ROWS[:-1], (*RAW_ROWS[-1][:10], 10072, "ok")], "application timestamp order"),
    ):
        write_raw(raw, rows)
        rejected(pcap, raw, output, message)


def main():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        pcap, raw, output = (root / name for name in ("test.pcap", "raw.csv", "timing.csv"))
        write_raw(raw)
        # The port error takes precedence over the missing capture.
        result = invoke(pcap, raw, output, port=43092)
        assert result.returncode == 2, result.stderr
        assert "argument --port: invalid choice:" in result.stderr and "43092" in result.stderr, result.stderr
        assert not output.exists()
        for endian, nano, port in (("<", False, None), (">", False, None),
                                   ("<", True, None), (">", True, PORT)):
            check_valid(pcap, raw, output, endian, nano, port)
        check_invalid(pcap, raw, output)
    print("packet timing fixtures passed")


if __name__ == "__main__":
    main()

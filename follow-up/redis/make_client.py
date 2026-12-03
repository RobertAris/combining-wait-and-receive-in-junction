"""Derive a Redis RESP2 client from either frozen Memcached client."""

import argparse
import hashlib
from pathlib import Path


SOURCE_HASHES = {
    "mc_probe.c": "be578a15de8503858c0fb13a301f7ae6b8b5f8c39620a752824f68d54970084c",
    "mc_coordinated.c": "5328160a8311437414a2875ba856b1793cce8e197d60cc99ca5d9c3c2bd3ce8f",
}

WIRE_REPLACEMENTS = (
    (
        r'''enum {
    CONNS = 2,
    KEYS = 64,
    PAYLOAD_BYTES = 64,
    GET_BYTES = sizeof("get k00\r\n") - 1,
    VALUE_HEADER_BYTES = sizeof("VALUE k00 0 64\r\n") - 1,
    REPLY_BYTES = VALUE_HEADER_BYTES + PAYLOAD_BYTES + sizeof("\r\nEND\r\n") - 1,''',
        r'''#define RESP_GET_PREFIX "*2\r\n$3\r\nGET\r\n$3\r\n"
#define RESP_SET_PREFIX "*3\r\n$3\r\nSET\r\n$3\r\n"
#define RESP_VALUE_HEADER "$64\r\n"
#define RESP_CRLF "\r\n"

enum {
    CONNS = 2,
    KEYS = 64,
    PAYLOAD_BYTES = 64,
    CRLF_BYTES = sizeof(RESP_CRLF) - 1,
    GET_BYTES = sizeof(RESP_GET_PREFIX "k00" RESP_CRLF) - 1,
    VALUE_HEADER_BYTES = sizeof(RESP_VALUE_HEADER) - 1,
    REPLY_BYTES = VALUE_HEADER_BYTES + PAYLOAD_BYTES + CRLF_BYTES,
    SET_BYTES = sizeof(RESP_SET_PREFIX "k00" RESP_CRLF) - 1 + REPLY_BYTES,''',
    ),
    (
        r'''        snprintf(wire[i].get, sizeof(wire[i].get), "get k%02u\r\n", i);
        snprintf(wire[i].reply, sizeof(wire[i].reply), "VALUE k%02u 0 64\r\n", i);
        memset(wire[i].reply + VALUE_HEADER_BYTES, 'A' + (int)(i % 26), PAYLOAD_BYTES);
        memcpy(wire[i].reply + VALUE_HEADER_BYTES + PAYLOAD_BYTES, "\r\nEND\r\n", 7);''',
        r'''        snprintf(wire[i].get, sizeof(wire[i].get), RESP_GET_PREFIX "k%02u" RESP_CRLF, i);
        memcpy(wire[i].reply, RESP_VALUE_HEADER, VALUE_HEADER_BYTES);
        char *payload = wire[i].reply + VALUE_HEADER_BYTES;
        memset(payload, 'A' + (int)(i % 26), PAYLOAD_BYTES);
        /* RESP bulk replies omit the key, so carry its digits in the value. */
        payload[0] = '0' + (int)(i / 10);
        payload[1] = '0' + (int)(i % 10);
        memcpy(payload + PAYLOAD_BYTES, RESP_CRLF, CRLF_BYTES);''',
    ),
    (
        r'''    char command[96];
    size_t length = (size_t)snprintf(command, sizeof(command), "set k%02u 0 0 64\r\n", key);
    memcpy(command + length, wire->reply + VALUE_HEADER_BYTES, PAYLOAD_BYTES + 2);
    length += PAYLOAD_BYTES + 2;''',
        r'''    char command[SET_BYTES];
    size_t prefix = (size_t)snprintf(command, sizeof(command),
                                     RESP_SET_PREFIX "k%02u" RESP_CRLF, key);
    memcpy(command + prefix, wire->reply, REPLY_BYTES);
    size_t length = sizeof(command);''',
    ),
    (r'    const char ack[] = "STORED\r\n";', r'    const char ack[] = "+OK\r\n";'),
)


def derive(source):
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if digest not in SOURCE_HASHES.values():
        raise ValueError(f"unrecognized Memcached baseline {source} (SHA-256 {digest})")

    code = data.decode("ascii")
    for original, replacement in WIRE_REPLACEMENTS:
        if code.count(original) != 1:
            raise ValueError(f"expected exactly one wire fragment in {source}: {original!r}")
        code = code.replace(original, replacement, 1)
    return code.encode("ascii")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, metavar="SOURCE.c")
    parser.add_argument("output", type=Path, metavar="OUT.c")
    args = parser.parse_args()
    try:
        code = derive(args.source)
        burst = Path(__file__).resolve().parents[1] / "burst"
        originals = {(burst / name).resolve() for name in SOURCE_HASHES}
        if args.output.resolve() in originals or (
            args.output.is_file()
            and hashlib.sha256(args.output.read_bytes()).hexdigest() in SOURCE_HASHES.values()
        ):
            raise ValueError(f"output would overwrite a Memcached baseline: {args.output}")
        args.output.write_bytes(code)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()

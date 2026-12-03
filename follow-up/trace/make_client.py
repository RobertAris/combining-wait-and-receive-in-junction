#!/usr/bin/env python3
"""Derive the trace GET client from the pinned coordinated ASCII client."""

import argparse
import hashlib
import os
from pathlib import Path
import stat
import tempfile


SOURCE_SHA256 = "5328160a8311437414a2875ba856b1793cce8e197d60cc99ca5d9c3c2bd3ce8f"
SOURCE_LIMIT = 64 * 1024

CATALOG_LIMITS = r'''    MAX_CATALOG_KEYS = 100000,
    MAX_KEY_BYTES = 250,
    MAX_VALUE_BYTES = 2048,
    MAX_WIRE_BYTES = 160 * 1024 * 1024,
    CATALOG_LINE_BYTES = 2 * 20 + MAX_KEY_BYTES + sizeof("\t\t\r\n"),
'''

CATALOG_LOADER = r'''static int read_catalog_line(FILE *file, char line[CATALOG_LINE_BYTES])
{
    size_t length = 0;
    int byte;
    while ((byte = fgetc(file)) != EOF) {
        if (length == CATALOG_LINE_BYTES - 1)
            return -1;
        line[length++] = (char)byte;
        if (byte == '\n')
            break;
    }
    if (ferror(file) || (length && !strip_line_end(line, length)))
        return -1;
    return length ? 1 : 0;
}

static bool parse_catalog_row(char *line, size_t ordinal, char **key, size_t *value_bytes)
{
    char *first = strchr(line, '\t');
    if (!first)
        return false;
    *first++ = '\0';
    char *last = strchr(first, '\t');
    if (!last)
        return false;
    *last++ = '\0';

    uint64_t id, bytes;
    size_t key_bytes = strlen(first);
    if (!decimal(line, &id) || id != ordinal || !key_bytes || key_bytes > MAX_KEY_BYTES ||
        !decimal(last, &bytes) || !bytes || bytes > MAX_VALUE_BYTES)
        return false;
    for (const char *p = first; *p; ++p) {
        char c = *p;
        if (!(('0' <= c && c <= '9') || ('A' <= c && c <= 'Z') || ('a' <= c && c <= 'z')))
            return false;
    }
    *key = first;
    *value_bytes = (size_t)bytes;
    return true;
}

static const char *build_wire_key(struct wire_key *wire, const char *key, size_t id,
                                  size_t value_bytes, size_t *remaining)
{
    static const char prefix[] = "get ";
    static const char crlf[] = "\r\n";
    static const char end[] = "\r\nEND\r\n";
    char header[MAX_KEY_BYTES + sizeof("VALUE  0 2048\r\n")];
    int header_bytes = snprintf(header, sizeof(header), "VALUE %s 0 %zu\r\n", key, value_bytes);
    if (header_bytes < 0 || (size_t)header_bytes >= sizeof(header))
        return "cannot format VALUE header";

    size_t key_bytes = strlen(key);
    size_t get_bytes = sizeof(prefix) - 1 + key_bytes + sizeof(crlf) - 1;
    size_t reply_bytes = (size_t)header_bytes + value_bytes + sizeof(end) - 1;
    if (get_bytes + reply_bytes > *remaining)
        return "wire memory limit exceeded";
    char *get = malloc(get_bytes + reply_bytes);
    if (!get)
        return "wire allocation failed";
    char *reply = get + get_bytes;
    memcpy(get, prefix, sizeof(prefix) - 1);
    memcpy(get + sizeof(prefix) - 1, key, key_bytes);
    memcpy(reply - (sizeof(crlf) - 1), crlf, sizeof(crlf) - 1);
    memcpy(reply, header, (size_t)header_bytes);
    char *value = reply + header_bytes;
    for (size_t j = 0; j < value_bytes; ++j)
        value[j] = (char)(33 + ((id * 17 + j * 13) % 90));
    memcpy(value + value_bytes, end, sizeof(end) - 1);

    *wire = (struct wire_key){.get = get, .reply = reply,
                              .get_bytes = get_bytes, .reply_bytes = reply_bytes};
    *remaining -= get_bytes + reply_bytes;
    return NULL;
}

static int compare_gets(const struct wire_key *left, const struct wire_key *right)
{
    size_t common = left->get_bytes < right->get_bytes ? left->get_bytes : right->get_bytes;
    int order = memcmp(left->get, right->get, common);
    if (order)
        return order;
    return (left->get_bytes > right->get_bytes) - (left->get_bytes < right->get_bytes);
}

static const char *check_unique_keys(const struct wire_key *wire, size_t count)
{
    /* Sort references in O(n log n) even for adversarial keys. Keep ID order in wire. */
    const struct wire_key **storage = malloc(2 * count * sizeof(*storage));
    if (!storage)
        return "duplicate check allocation failed";
    const struct wire_key **src = storage, **dst = storage + count;
    for (size_t i = 0; i < count; ++i)
        src[i] = &wire[i];
    for (size_t width = 1; width < count; width *= 2) {
        for (size_t start = 0; start < count; start += 2 * width) {
            size_t middle = start + width < count ? start + width : count;
            size_t end = middle + width < count ? middle + width : count;
            size_t left = start, right = middle;
            for (size_t i = start; i < end; ++i) {
                if (left < middle && (right == end || compare_gets(src[left], src[right]) <= 0))
                    dst[i] = src[left++];
                else
                    dst[i] = src[right++];
            }
        }
        const struct wire_key **swap = src;
        src = dst;
        dst = swap;
    }
    const char *error = NULL;
    for (size_t i = 1; i < count; ++i) {
        if (compare_gets(src[i - 1], src[i]) == 0) {
            error = "duplicate wire key";
            break;
        }
    }
    free(storage);
    return error;
}

static void free_wire_keys(struct wire_key *wire, size_t count)
{
    for (size_t i = 0; i < count; ++i)
        free(wire[i].get);
    free(wire);
}

static FILE *open_catalog(const char *path)
{
    /* O_NONBLOCK also prevents a FIFO from stalling open before fstat can reject it. */
    int fd = open(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0) {
        perror("open MC_CATALOG");
        return NULL;
    }
    struct stat info;
    if (fstat(fd, &info) < 0 || !S_ISREG(info.st_mode)) {
        fprintf(stderr, "MC_CATALOG must be a regular file\n");
        close(fd);
        return NULL;
    }
    FILE *file = fdopen(fd, "r");
    if (!file) {
        perror("read MC_CATALOG");
        close(fd);
    }
    return file;
}

static struct wire_key *load_catalog(const char *path, size_t *count)
{
    if (!path || !*path) {
        fprintf(stderr, "MC_CATALOG must name a catalog file\n");
        return NULL;
    }
    FILE *file = open_catalog(path);
    if (!file)
        return NULL;

    char line[CATALOG_LINE_BYTES];
    struct wire_key *wire = NULL;
    size_t used = 0, remaining = MAX_WIRE_BYTES;
    const char *error = "invalid header";
    if (read_catalog_line(file, line) != 1 || strcmp(line, "id\tkey\tbytes") != 0)
        goto done;
    error = "catalog index allocation failed";
    wire = calloc(MAX_CATALOG_KEYS, sizeof(*wire));
    if (!wire)
        goto done;

    int rc;
    while ((rc = read_catalog_line(file, line)) == 1) {
        char *key;
        size_t value_bytes;
        error = "too many entries";
        if (used == MAX_CATALOG_KEYS)
            goto done;
        error = "invalid entry";
        if (!parse_catalog_row(line, used, &key, &value_bytes))
            goto done;
        error = build_wire_key(&wire[used], key, used, value_bytes, &remaining);
        if (error)
            goto done;
        ++used;
    }
    if (rc < 0)
        error = "invalid or unreadable line";
    else
        error = used ? check_unique_keys(wire, used) : "empty catalog";

done:
    if (fclose(file) == EOF && !error)
        error = "close failed";
    if (error) {
        fprintf(stderr, "MC_CATALOG: %s (after %zu entries)\n", error, used);
        free_wire_keys(wire, used);
        return NULL;
    }
    *count = used;
    return wire;
}

'''


def replace_once(source, old, new):
    if source.count(old) != 1:
        raise ValueError(f"expected one source anchor for {old.splitlines()[0]!r}")
    return source.replace(old, new, 1)


def replace_region(source, start, end, replacement):
    start_at = source.index(start)
    end_at = source.index(end, start_at)
    return replace_once(source, source[start_at:end_at], replacement)


def derive(source):
    source = replace_once(source, "#define _POSIX_C_SOURCE 200809L\n",
                          "#define _POSIX_C_SOURCE 200809L\n"
                          "#ifdef __APPLE__\n#define _DARWIN_C_SOURCE 1\n#endif\n")
    source = replace_once(source, "#include <sys/socket.h>\n",
                          "#include <sys/socket.h>\n#include <sys/stat.h>\n")
    source = replace_region(source, "    KEYS = 64,", "    SEND_BUDGET", CATALOG_LIMITS)
    source = replace_once(source, "    char get[GET_BYTES + 1];\n    char reply[REPLY_BYTES];",
                          "    char *get;\n    const char *reply;\n    size_t get_bytes, reply_bytes;")
    source = replace_once(source, "size_t ordinal, struct request *row)",
                          "size_t ordinal, size_t key_count,\n                      struct request *row)")
    source = replace_once(source, "key >= KEYS", "key >= key_count")
    source = replace_once(source, "const char *path, size_t *count, size_t heads[CONNS])",
                          "const char *path, size_t key_count,\n"
                          "                                     size_t *count, size_t heads[CONNS])")
    source = replace_once(source, "parse_row(line, used, &row)", "parse_row(line, used, key_count, &row)")
    source = replace_region(source, "static void build_wire_keys(",
                            "static bool setup_time_left(", CATALOG_LOADER)
    source = replace_region(source, "static const char *store_key(",
                            "static const char *prepare_cache(", "")
    source = replace_once(source, "prepare_cache(struct connection conns[CONNS], const struct sockaddr_in *peer,\n"
                          "                                 const struct wire_key wire[KEYS])",
                          "prepare_connections(struct connection conns[CONNS],\n"
                          "                                       const struct sockaddr_in *peer)")
    source = replace_region(source, "    for (unsigned i = 0; i < KEYS; ++i)", "    return NULL;\n}", "")
    if source.count("const struct wire_key wire[KEYS]") != 3:
        raise ValueError("expected three measured wire-table parameters")
    source = source.replace("const struct wire_key wire[KEYS]", "const struct wire_key *wire")
    source = replace_once(source, "        const char *data = wire[row->key].get + conn->sent_bytes;\n"
                          "        size_t remaining = GET_BYTES - conn->sent_bytes;",
                          "        const struct wire_key *key = &wire[row->key];\n"
                          "        const char *data = key->get + conn->sent_bytes;\n"
                          "        size_t remaining = key->get_bytes - conn->sent_bytes;")
    source = replace_once(source, "        size_t take = REPLY_BYTES - conn->recv_bytes;",
                          "        const struct wire_key *key = &wire[row->key];\n"
                          "        size_t take = key->reply_bytes - conn->recv_bytes;")
    source = replace_once(source, "wire[row->key].reply + conn->recv_bytes", "key->reply + conn->recv_bytes")
    source = replace_once(source, "conn->recv_bytes == REPLY_BYTES", "conn->recv_bytes == key->reply_bytes")
    source = replace_once(source, "    size_t count, heads[CONNS] = {NO_ROW, NO_ROW};\n"
                          "    struct request *rows = load_schedule(argv[3], &count, heads);\n"
                          "    if (!rows)\n        return EXIT_FAILURE;",
                          "    size_t key_count;\n"
                          "    struct wire_key *wire = load_catalog(getenv(\"MC_CATALOG\"), &key_count);\n"
                          "    if (!wire)\n        return EXIT_FAILURE;\n\n"
                          "    size_t count, heads[CONNS] = {NO_ROW, NO_ROW};\n"
                          "    struct request *rows = load_schedule(argv[3], key_count, &count, heads);\n"
                          "    if (!rows) {\n"
                          "        free_wire_keys(wire, key_count);\n"
                          "        return EXIT_FAILURE;\n"
                          "    }")
    if source.count("free(rows);") != 4:
        raise ValueError("expected one schedule cleanup and three main cleanups")
    before_main, main = source.split("\nint main(", 1)
    main = main.replace("        free(rows);", "        free(rows);\n        free_wire_keys(wire, key_count);")
    main = replace_once(main, "    struct wire_key wire[KEYS];\n    build_wire_keys(wire);\n", "")
    main = replace_once(main, "prepare_cache(conns, &peer, wire)", "prepare_connections(conns, &peer)")
    main = replace_once(main, "    free(rows);\n    return success", "    free(rows);\n"
                        "    free_wire_keys(wire, key_count);\n    return success")
    return "/* Generated by follow-up/trace/make_client.py. */\n" + before_main + "\nint main(" + main


def read_pinned_source(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise ValueError("source must be a regular file")
        data = file.read(SOURCE_LIMIT + 1)
    if len(data) > SOURCE_LIMIT or hashlib.sha256(data).hexdigest() != SOURCE_SHA256:
        raise ValueError("source SHA-256 does not match the pinned coordinated client")
    return data.decode("ascii")


def publish(path, source):
    fd, temporary = tempfile.mkstemp(prefix=".mc-trace-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(source.encode("ascii"))
        os.link(temporary, path)
    finally:
        os.unlink(temporary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path, metavar="BASE_MC_COORDINATED.c")
    parser.add_argument("output", type=Path, metavar="NEW.c")
    args = parser.parse_args()
    try:
        publish(args.output, derive(read_pinned_source(args.base)))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()

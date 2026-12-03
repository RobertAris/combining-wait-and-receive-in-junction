#!/usr/bin/env python3
"""Apply the exact patch and exercise the client state machine offline.

The fixture replaces kernel setup and teardown. The patched client's real
release loop, SQ publication, CQ consumption, receive parser, and readiness
handling run against synthetic rings and local socketpairs.
"""

import hashlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SOURCE_SHA256 = "52595bddd8458299606eb1f532c9e19518594993c230ab06f6ec545377723fd2"
HERE = Path(__file__).resolve().parent

FIXTURE_ABI = r"""
#include <assert.h>
#ifndef __linux__
/* Only the fields exercised by the state tests. No Linux ABI claim on Mac. */
struct io_uring_sqe {
    unsigned opcode;
    int fd;
    uintptr_t addr;
    uint32_t len, msg_flags;
    uint64_t user_data;
};
struct io_uring_cqe { uint64_t user_data; int32_t res; uint32_t flags; };
enum {
    SYS_io_uring_enter = 426, IORING_OP_SEND = 26, IORING_SQ_NEED_WAKEUP = 1,
    IORING_ENTER_SQ_WAKEUP = 2, IORING_SQ_CQ_OVERFLOW = 2
};
#endif
static uint64_t clock_ns;
static unsigned wake_calls, wake_interrupts;

static int fixture_clock(clockid_t clock, struct timespec *ts)
{
    assert(clock == CLOCK_MONOTONIC);
    ts->tv_sec = (time_t)(clock_ns / 1000000000);
    ts->tv_nsec = (long)(clock_ns % 1000000000);
    return 0;
}

static long fixture_enter(long call, int fd, unsigned submit, unsigned complete,
                          unsigned flags, const void *sig, size_t size)
{
    assert(call == SYS_io_uring_enter && fd == 100);
    assert(!submit && !complete && flags == IORING_ENTER_SQ_WAKEUP && !sig && !size);
    ++wake_calls;
    if (wake_interrupts) {
        --wake_interrupts;
        errno = EINTR;
        return -1;
    }
    return 0;
}

#define clock_gettime fixture_clock
/* Intercept the wake syscall and verify its arguments. */
#define syscall(call, fd, submit, complete, flags, sig, size) \
    fixture_enter(call, fd, submit, complete, flags, sig, size)
"""

FIXTURE_SETUP = r"""
/* The harness owns every synthetic ring and never runs client_main. */
static bool sqpoll_setup(struct Client *c) { (void)c; abort(); }
static bool sqpoll_verify(struct Client *c) { (void)c; abort(); }
static void sqpoll_close(struct Client *c) { (void)c; abort(); }

"""

FIXTURE_TESTS = r"""
struct Fixture {
    struct Client client;
    struct Conn conn;
    struct Request requests[6];
    struct Arrival arrivals[6];
    struct Result results[6];
    struct SqRing ring;
    struct io_uring_sqe sq[2];
    struct io_uring_cqe cq[2];
    uint32_t sq_head, sq_tail, sq_flags, sq_dropped, sq_array[2];
    uint32_t cq_head, cq_tail, cq_overflow;
#ifndef __linux__
    struct pollfd pollfd;
#endif
    int peer;
    uint32_t cursor;
};

static void setup(struct Fixture *f, unsigned n)
{
    int sv[2];
    assert(socketpair(AF_UNIX, SOCK_STREAM, 0, sv) == 0);
    assert(fcntl(sv[0], F_SETFL, O_NONBLOCK) == 0);
    f->peer = sv[1];
    f->client = (struct Client){
        .start = 1000, .end = 2000, .deadline = 3000, .shards = 1,
        .conns = &f->conn, .nconns = 1, .nrows = n, .remaining = n,
        .requests = f->requests, .arrivals = f->arrivals, .results = f->results,
        .ring = &f->ring,
#ifdef __linux__
        .epoll_fd = epoll_create1(EPOLL_CLOEXEC),
#else
        .pollfds = &f->pollfd,
#endif
    };
    f->conn = (struct Conn){.fd = sv[0], .remaining = n, .pending = NONE};
    for (unsigned i = 0; i < n; ++i) {
        f->requests[i] = (struct Request){.next = NONE, .key = i, .operation = i % 2};
        f->arrivals[i] = (struct Arrival){.due = i * 10, .ordinal = i, .index = i};
    }
    f->ring = (struct SqRing){
        .fd = 100, .sqes = f->sq, .cqes = f->cq, .sq_entries = 2, .cq_entries = 2,
        .sq_head = &f->sq_head, .sq_tail = &f->sq_tail, .sq_array = f->sq_array,
        .sq_flags = &f->sq_flags, .sq_dropped = &f->sq_dropped,
        .cq_head = &f->cq_head, .cq_tail = &f->cq_tail, .cq_overflow = &f->cq_overflow,
    };
    clock_ns = 999;
    assert(watch(&f->client, 0, true, false));
}

static void teardown(struct Fixture *f)
{
    if (f->conn.fd >= 0)
        close_conn(&f->client, 0);
    close(f->peer);
#ifdef __linux__
    close(f->client.epoll_fd);
#endif
}

static void due(struct Fixture *f, uint64_t time)
{
    clock_ns = time;
    release_due(&f->client, &f->cursor, clock_ns);
}

static unsigned command_length(unsigned index)
{
    return index % 2 ? SET_LEN : GET_LEN;
}

static uint64_t take_sq(struct Fixture *f, unsigned index, unsigned offset)
{
    assert(f->conn.send_active && f->sq_tail - f->sq_head == 1);
    struct io_uring_sqe *sq = &f->sq[f->sq_array[f->sq_head++ & 1]];
    const char *command = index % 2 ? wire[index].set : wire[index].get;
    assert(sq->opcode == IORING_OP_SEND && sq->fd == f->conn.fd);
    assert(sq->msg_flags == MSG_DONTWAIT && sq->len == command_length(index) - offset);
    assert(sq->user_data == (uint64_t)index << 32);
    assert(memcmp((const char *)sq->addr, command + offset, sq->len) == 0);
    return sq->user_data;
}

static void cq(struct Fixture *f, uint64_t token, int result, uint64_t time)
{
    clock_ns = time;
    f->cq[f->cq_tail++ & 1] = (struct io_uring_cqe){.user_data = token, .res = result};
    assert(sqpoll_reap(&f->client));
}

static void reply(struct Fixture *f, const char *bytes, size_t length)
{
    assert(send(f->peer, bytes, length, 0) == (ssize_t)length);
}

static void rx(struct Fixture *f, uint64_t time)
{
    clock_ns = time;
    service(&f->client, 0, true, false, false, false);
}

static void reordered_rx_and_fin(void)
{
    struct Fixture f = {0};
    setup(&f, 2);
    due(&f, 1010);
    cq(&f, take_sq(&f, 0, 0), GET_LEN, 1050);
    uint64_t second = take_sq(&f, 1, 0);
    char both[VALUE_LEN + 3];
    memcpy(both, wire[0].value, VALUE_LEN);
    memcpy(both + VALUE_LEN, "STO", 3);
    reply(&f, both, sizeof(both));
    rx(&f, 1100);
    assert(f.results[0].received == 1100 && !f.results[1].received && f.conn.matched == 3);
    reply(&f, "RED\r\n", 5);
    assert(shutdown(f.peer, SHUT_WR) == 0);
    rx(&f, 1150);
    assert(f.conn.read_stopped && f.conn.fd >= 0 && f.conn.early_received == 1150);
    assert(!f.results[1].received && !f.results[1].written && f.client.remaining == 1);
    cq(&f, second, SET_LEN, 1200);
    assert(f.results[1].received == 1150 && f.results[1].written == 1200);
    assert(!f.client.remaining && !f.conn.failed && f.conn.fd == -1);
    teardown(&f);
}

static void retries_and_partial_response(void)
{
    struct Fixture f = {0};
    setup(&f, 1);
    f.sq_flags = IORING_SQ_NEED_WAKEUP;
    wake_interrupts = 1;
    due(&f, 1000);
    assert(wake_calls == 2);
    f.sq_flags = 0;
    cq(&f, take_sq(&f, 0, 0), 5, 1050);
    assert(f.conn.sent == 5 && f.conn.write_blocked && !f.conn.count && !f.results[0].written);
    assert(wait_events(&f.client, 0));
    cq(&f, take_sq(&f, 0, 5), -EAGAIN, 1100);
    assert(f.conn.sent == 5 && f.conn.write_blocked && f.sq_head == f.sq_tail);
    assert(wait_events(&f.client, 0));
    cq(&f, take_sq(&f, 0, 5), -EINTR, 1150);
    assert(f.conn.sent == 5 && f.conn.write_blocked && f.sq_head == f.sq_tail);
    assert(wait_events(&f.client, 0));
    uint64_t last = take_sq(&f, 0, 5);
    reply(&f, wire[0].value, 8);
    rx(&f, 1200);
    assert(f.conn.matched == 8 && !f.conn.count);
    cq(&f, last, GET_LEN - 5, 1250);
    assert(f.conn.matched == 8 && f.conn.count == 1 && !f.results[0].received);
    reply(&f, wire[0].value + 8, VALUE_LEN - 8);
    rx(&f, 1300);
    assert(!f.client.remaining && !f.conn.failed && !f.conn.matched);
    assert(f.results[0].attempted == 1000 && f.results[0].written == 1250 &&
           f.results[0].received == 1300);
    teardown(&f);
}

static void depth_release_and_deadline(void)
{
    struct Fixture f = {0};
    setup(&f, 6);
    due(&f, 999);
    assert(!f.cursor && !f.sq_tail);
    due(&f, 1000);
    assert(f.cursor == 1 && !f.results[1].attempted);
    due(&f, 1040);
    assert(f.cursor == 5 && f.sq_tail == 1 && !f.results[5].attempted);
    for (unsigned i = 0; i < DEPTH; ++i)
        cq(&f, take_sq(&f, i, 0), (int)command_length(i), 1050 + i);
    assert(f.conn.count == DEPTH && !f.conn.send_active && f.conn.pending == DEPTH);
    assert(!f.results[DEPTH].attempted && !f.results[5].attempted);
    reply(&f, wire[0].value, VALUE_LEN);
    rx(&f, 1100);
    assert(f.conn.count == DEPTH - 1 && f.conn.send_active && f.results[DEPTH].attempted == 1100);
    cq(&f, take_sq(&f, DEPTH, 0), GET_LEN, 3000);
    assert(!f.results[DEPTH].written && f.cq_head + 1 == f.cq_tail);
    due(&f, 3000);
    assert(f.cursor == 5 && !f.results[5].attempted);
    teardown(&f);
}

static void sq_backpressure(void)
{
    struct Fixture f = {0};
    setup(&f, 1);
    f.sq_head = UINT32_MAX;
    f.sq_tail = 1; /* Full after wrapping. Simulate a stale published SQ head. */
    due(&f, 1000);
    assert(f.conn.write_blocked && !f.conn.send_active && !f.results[0].attempted);
    f.sq_head = 1;
    clock_ns = 1050;
    assert(wait_events(&f.client, 0));
    assert(!f.conn.write_blocked && f.results[0].attempted == 1050);
    cq(&f, take_sq(&f, 0, 0), GET_LEN, 1100);
    teardown(&f);
}

static void terminal_send_preserves_previous_reply(void)
{
    struct Fixture f = {0};
    setup(&f, 2);
    due(&f, 1010);
    cq(&f, take_sq(&f, 0, 0), GET_LEN, 1050);
    reply(&f, wire[0].value, VALUE_LEN);
    cq(&f, take_sq(&f, 1, 0), -EPIPE, 1100);
    assert(f.conn.failed && f.conn.fd == -1 && !f.client.remaining);
    assert(f.results[0].received == 1100 && !f.results[1].written && !f.results[1].received);
    teardown(&f);
}

static void read_failed_results(const struct Client *c, unsigned char *output, size_t size)
{
    FILE *file = tmpfile();
    assert(file);
    int fd = dup(fileno(file)); /* write_results owns and closes its stream. */
    assert(fd >= 0);
    assert(!write_results(file, c));
    assert(pread(fd, output, size, 0) == (ssize_t)size);
    assert(close(fd) == 0);
}

static void complete_reply_at_deadline(void)
{
    struct Fixture f = {0};
    setup(&f, 1);
    due(&f, 1000);
    uint64_t token = take_sq(&f, 0, 0);
    reply(&f, wire[0].value, VALUE_LEN);
    rx(&f, 1150);

    f.cq[f.cq_tail++ & 1] = (struct io_uring_cqe){.user_data = token, .res = GET_LEN};
    clock_ns = f.client.deadline;
    run(&f.client);
    assert(f.conn.send_active && f.cq_head == 0 && f.cq_tail == 1);
    assert(!f.conn.failed && !f.client.first_fault && !f.client.wait_failed);
    teardown(&f);

    unsigned char output[RESULT_HEADER + RESULT_ROW];
    read_failed_results(&f.client, output, sizeof(output));
    const unsigned char *row = output + RESULT_HEADER;
    assert(get_le(row, 8) == 1000);
    assert(get_le(row + 8, 8) == 0);
    assert(get_le(row + 16, 8) == 1150);
    assert(row[24] == TIMEOUT);
}

static void receive_fault_at_deadline(bool partial_fin)
{
    struct Fixture f = {0};
    setup(&f, 2);
    due(&f, 1010);
    cq(&f, take_sq(&f, 0, 0), GET_LEN, 1050);
    uint64_t second = take_sq(&f, 1, 0);
    reply(&f, wire[0].value, VALUE_LEN);
    rx(&f, 1100);
    if (partial_fin) {
        reply(&f, "STO", 3);
        assert(shutdown(f.peer, SHUT_WR) == 0);
    } else {
        reply(&f, "X", 1);
    }
    rx(&f, 1150);

    if (!partial_fin)
        f.cq[f.cq_tail++ & 1] = (struct io_uring_cqe){.user_data = second, .res = SET_LEN};
    clock_ns = f.client.deadline;
    run(&f.client);
    assert(f.conn.read_stopped && f.conn.fd >= 0 && f.conn.send_active);
    assert(f.conn.pending == 1 && f.client.remaining == 1);
    assert(f.conn.matched == (partial_fin ? 3u : 0u));
    assert(f.cq_tail - f.cq_head == (partial_fin ? 0u : 1u));
    teardown(&f);

    unsigned char output[RESULT_HEADER + 2 * RESULT_ROW];
    read_failed_results(&f.client, output, sizeof(output));
    const unsigned char *first = output + RESULT_HEADER;
    const unsigned char *next = first + RESULT_ROW;
    assert(first[24] == VALIDATED && get_le(first, 8) == 1010);
    assert(get_le(first + 8, 8) == 1050 && get_le(first + 16, 8) == 1100);
    assert(next[24] == ERROR && get_le(next, 8) == 1050);
    assert(get_le(next + 8, 8) == 0 && get_le(next + 16, 8) == 0);
    const char *fault = partial_fin ? "peer closed before completing its stream" :
                                     "unexpected response bytes";
    assert(f.client.first_fault && strcmp(f.client.first_fault, fault) == 0);
}

static void invalid_reply_and_cqe(void)
{
    struct Fixture f = {0};
    setup(&f, 1);
    due(&f, 1000);
    uint64_t token = take_sq(&f, 0, 0);
    reply(&f, wire[0].value, 1);
    rx(&f, 1100);
    cq(&f, token, 1, 1200);
    assert(f.conn.failed && !f.results[0].written && !f.results[0].received);
    teardown(&f);

    f = (struct Fixture){0};
    setup(&f, 1);
    due(&f, 1000);
    token = take_sq(&f, 0, 0);
    reply(&f, "X", 1);
    rx(&f, 1100);
    cq(&f, token, GET_LEN, 1200);
    assert(f.conn.failed && f.results[0].written == 1200 && !f.results[0].received);
    teardown(&f);

    f = (struct Fixture){0};
    setup(&f, 1);
    due(&f, 1000);
    token = take_sq(&f, 0, 0);
    f.cq[0] = (struct io_uring_cqe){.user_data = token | (1ULL << 32), .res = GET_LEN};
    f.cq_tail = 1;
    assert(!sqpoll_reap(&f.client) && !f.results[0].written);
    f.cq_overflow = 1;
    assert(!sqpoll_reap(&f.client) && !f.cq_head);
    teardown(&f);
}

int main(void)
{
    init_wire();
    reordered_rx_and_fin();
    retries_and_partial_response();
    depth_release_and_deadline();
    sq_backpressure();
    terminal_send_preserves_previous_reply();
    complete_reply_at_deadline();
    receive_fault_at_deadline(false);
    receive_fault_at_deadline(true);
    invalid_reply_and_cqe();
    puts("PASS offline SQ/CQ, FIFO, timing, retry and protocol fixtures");
}
"""


def run(*args, cwd):
    subprocess.run(args, cwd=cwd, check=True, timeout=20)


def fixture_source(client):
    guard = "#if defined(USE_SQPOLL) && !defined(__linux__)\n#error USE_SQPOLL requires Linux\n#endif\n"
    transport = "/* Linux SQPOLL transport */\n#if defined(USE_SQPOLL) && defined(__linux__)"
    assert client.startswith(guard) and client.count(transport) == 1
    client = client.removeprefix(guard).replace(transport, "#ifdef USE_SQPOLL")
    client = client.replace("\n#define NS_PER_MS", FIXTURE_ABI + "\n#define NS_PER_MS", 1)
    start = client.index("static int sibling_of(")
    end = client.index("/* Wire data are initialized once", start)
    return ("#define main client_main\n" + client[:start] + FIXTURE_SETUP + client[end:]
            + "\n#undef main\n" + FIXTURE_TESTS)


def main():
    source = (HERE / "usr_client.c").read_bytes()
    if hashlib.sha256(source).hexdigest() != SOURCE_SHA256:
        raise SystemExit("usr_client.c does not match the approved patch input")
    cc = ["cc", "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror"]
    with tempfile.TemporaryDirectory(prefix="check-sqpoll-") as tmp:
        work = Path(tmp)
        (work / "baseline.c").write_bytes(source)
        shutil.copyfile(work / "baseline.c", work / "usr_client.c")
        run("git", "apply", "--check", "--whitespace=error", str(HERE / "sqpoll-client.patch"), cwd=work)
        run("git", "apply", "--whitespace=error", str(HERE / "sqpoll-client.patch"), cwd=work)
        run(*cc, "baseline.c", "-o", "baseline", cwd=work)
        run(*cc, "usr_client.c", "-o", "normal", cwd=work)
        print("PASS exact input, patch application and portable normal builds", flush=True)
        if sys.platform == "linux":
            run(*cc, "-DUSE_SQPOLL", "usr_client.c", "-o", "sqpoll", cwd=work)
            print("PASS native Linux SQPOLL build", flush=True)
        else:
            print("SKIP native Linux SQPOLL build on this host", flush=True)
        client = (work / "usr_client.c").read_text()
        (work / "fixture.c").write_text(fixture_source(client))
        run(*cc, "-DUSE_SQPOLL", "fixture.c", "-o", "fixture", cwd=work)
        run(str(work / "fixture"), cwd=work)
        print("SKIP real SQPOLL setup and affinity verification (offline check)")


if __name__ == "__main__":
    main()

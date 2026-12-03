#!/usr/bin/env python3
"""Exercise the staged echo server with scripted wait results and sends."""

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory


EPOLL_HEADER = r"""
#include <stdint.h>
#define EPOLL_CLOEXEC 1
#define EPOLLIN 2
#define EPOLLRDHUP 4
#define EPOLL_CTL_ADD 5
#define EPOLL_CTL_DEL 6
struct epoll_event { uint32_t events; union { uint32_t u32; uint64_t u64; } data; };
int epoll_create1(int);
int epoll_ctl(int, int, int, struct epoll_event *);
int epoll_wait(int, struct epoll_event *, int, int);
"""

WAIT_HEADER = r"""
#include <stddef.h>
#include <stdint.h>
enum { JUNCTION_WAIT_RECV_MAX_RESULTS = 8 };
struct junction_wait_recv_result { uint64_t user_data; int64_t result; };
struct junction_wait_recv_span {
    uint64_t user_data;
    int64_t result;
    const void *data;
    uint64_t backing_bytes;
};
long junction_wait_recv_create(size_t);
long junction_wait_recv_add(int, int, void *, size_t, uint64_t);
long junction_wait_recv_remove(int, int);
long junction_wait_recv(int, struct junction_wait_recv_result *, size_t, int64_t);
long junction_wait_recv_borrow(int, struct junction_wait_recv_span *, size_t, int64_t);
long junction_wait_recv_release(int);
"""

HARNESS = r"""
#define main echo_server_main
#define send scripted_send
#define close scripted_close
#define nanosleep scripted_sleep
#include "echo_server.c"
#undef main
#undef send
#undef close
#undef nanosleep
#include <assert.h>

enum { FRAME = 64, SPLIT = 19, WAIT_FD = 100, PEER_FD = 200 };
enum scenario { ECHO, TERMINAL, MIXED, SEND_ERROR, SLEEP_ERROR, RELEASE_ERROR };
static const char *const scenarios[] = {
    "echo", "terminal", "mixed", "send-error", "sleep-error", "release-error",
};
struct record { uint64_t cookie; int64_t length; size_t offset; uint64_t backing; };
struct batch { long count; struct record records[2]; };
static const struct batch echo_batches[] = {
    {2, {{0, SPLIT, 0, 128}, {1, FRAME, 2 * FRAME, 256}}},
    {1, {{0, 2 * FRAME - SPLIT, SPLIT, 320}}},
};
static const struct batch terminal_batch = {1, {{0, 0, 0, 0}}};
static const struct batch mixed_batch = {2, {{0, -ECONNRESET, 0, 0}, {1, FRAME, 0, 192}}};
static const struct batch single_batch = {1, {{0, FRAME, 0, 192}}};
static enum scenario scenario;
static struct server server = {.listener = -1, .wait_fd = -1};
static unsigned char frames[3 * FRAME];
static unsigned char borrowed_data[2][2 * FRAME];
static unsigned char *copied_data[2];
static unsigned int waits, batches, sleeps, releases, sends, removed, closed;
static bool lease, held;

int epoll_create1(int flags) { (void)flags; abort(); }
int epoll_ctl(int fd, int op, int sock, struct epoll_event *event)
{
    (void)fd; (void)op; (void)sock; (void)event; abort();
}
int epoll_wait(int fd, struct epoll_event *events, int count, int timeout)
{
    (void)fd; (void)events; (void)count; (void)timeout; abort();
}

long junction_wait_recv_create(size_t budget)
{
    assert(budget == RECEIVE_SIZE);
    return WAIT_FD;
}

long junction_wait_recv_add(int fd, int sock, void *data, size_t size, uint64_t cookie)
{
    assert(fd == WAIT_FD && cookie < 2 && sock == PEER_FD + (int)cookie);
    assert(data == server.connections[cookie].received && size == RECEIVE_SIZE);
    copied_data[cookie] = data;
    return 0;
}

long junction_wait_recv_remove(int fd, int sock)
{
    assert((!lease || scenario == RELEASE_ERROR) && !closed && removed < 2);
    assert(fd == WAIT_FD && sock == PEER_FD + 1 - (int)removed);
    ++removed;
    return 0;
}

int scripted_close(int fd)
{
    assert(removed == 2 && closed < 3);
    assert(fd == (closed == 0 ? WAIT_FD : PEER_FD + (int)closed - 1));
    if (fd == WAIT_FD)
        lease = false;
    ++closed;
    return 0;
}

static const struct batch *next_batch(int fd, size_t limit, int64_t timeout, enum mode mode)
{
    assert(fd == WAIT_FD && limit == BATCH_SIZE && timeout == -1);
    assert(!lease && !removed && server.options.mode == mode);
    if (++waits == 1)
        return NULL; // The first wait is interrupted before acquiring anything.
    held = false;
    unsigned int index = batches++;
    if (scenario == ECHO) {
        assert(index < sizeof(echo_batches) / sizeof(echo_batches[0]));
        return &echo_batches[index];
    }
    assert(index == 0);
    if (scenario == TERMINAL)
        return &terminal_batch;
    if (scenario == MIXED)
        return &mixed_batch;
    return &single_batch;
}

long junction_wait_recv(int fd, struct junction_wait_recv_result *out, size_t limit,
                        int64_t timeout)
{
    const struct batch *batch = next_batch(fd, limit, timeout, NATIVE);
    if (!batch)
        return -EINTR;
    for (long i = 0; i < batch->count; ++i) {
        struct record record = batch->records[i];
        out[i] = (struct junction_wait_recv_result){record.cookie, record.length};
        if (record.length > 0)
            memcpy(copied_data[record.cookie], frames + record.offset, (size_t)record.length);
    }
    return batch->count;
}

long junction_wait_recv_borrow(int fd, struct junction_wait_recv_span *out, size_t limit,
                               int64_t timeout)
{
    const struct batch *batch = next_batch(fd, limit, timeout, BORROW);
    if (!batch)
        return -EINTR;
    for (long i = 0; i < batch->count; ++i) {
        struct record record = batch->records[i];
        out[i] = (struct junction_wait_recv_span){record.cookie, record.length, NULL, record.backing};
        if (record.length > 0) {
            memcpy(borrowed_data[i], frames + record.offset, (size_t)record.length);
            out[i].data = borrowed_data[i];
            lease = true;
        }
    }
    return batch->count;
}

long junction_wait_recv_release(int fd)
{
    assert(fd == WAIT_FD && lease && !removed);
    ++releases;
    if (scenario == RELEASE_ERROR)
        return -EIO;
    if (scenario == ECHO)
        assert(sends == (batches == 1 ? 1u : 3u));
    // Force fragments to survive retirement of the borrowed storage.
    memset(borrowed_data, 0, sizeof(borrowed_data));
    lease = false;
    return 0;
}

int scripted_sleep(const struct timespec *delay, struct timespec *remaining)
{
    assert(delay->tv_sec == 0 && server.options.hold_us && !held && scenario != TERMINAL);
    assert(server.options.mode != BORROW || lease);
    assert(server.connections[0].pending == (scenario == ECHO && batches == 2 ? SPLIT : 0));
    long ns = (long)server.options.hold_us * 1000;
    ++sleeps;
    if (scenario == ECHO && sleeps == 1) {
        assert(delay->tv_nsec == ns);
        *remaining = (struct timespec){.tv_nsec = ns / 2};
        errno = EINTR;
        return -1;
    }
    assert(delay->tv_nsec == (scenario == ECHO && sleeps == 2 ? ns / 2 : ns));
    if (scenario == SLEEP_ERROR) {
        errno = EINVAL;
        return -1;
    }
    held = true;
    return 0;
}

ssize_t scripted_send(int fd, const void *data, size_t length, int flags)
{
    assert(!removed && flags == MSG_NOSIGNAL && length == FRAME);
    assert(server.options.hold_us == 0 || held);
    assert(server.options.mode != BORROW || lease);
    unsigned int index = sends++;
    if (scenario != ECHO) {
        assert((scenario == SEND_ERROR || scenario == RELEASE_ERROR) && !index && fd == PEER_FD);
        if (scenario == SEND_ERROR) {
            errno = EPIPE;
            return -1;
        }
        return FRAME;
    }
    const size_t offsets[] = {2 * FRAME, 0, FRAME};
    assert(index < 3 && fd == (index == 0 ? PEER_FD + 1 : PEER_FD));
    assert(memcmp(data, frames + offsets[index], FRAME) == 0);
    if (index != 1 && server.options.mode == BORROW)
        assert(data == (index == 0 ? borrowed_data[1] : borrowed_data[0] + FRAME - SPLIT));
    return FRAME;
}

int main(int argc, char **argv)
{
    assert(argc == 3);
    bool parse_only = strcmp(argv[1], "parse") == 0;
    if (!parse_only) {
        while ((size_t)scenario < sizeof(scenarios) / sizeof(scenarios[0]) &&
               strcmp(argv[1], scenarios[scenario]) != 0)
            ++scenario;
        assert((size_t)scenario < sizeof(scenarios) / sizeof(scenarios[0]));
    }
    char *args[] = {argv[0], "--bind", "127.0.0.1", "--port", "0", "--registered", "2",
                    "--mode", argv[2], "--size", "64", "--warmup", "0", "--count",
                    scenario == ECHO ? "3" : "1", NULL};
    if (!parse_options((int)(sizeof(args) / sizeof(args[0])) - 1, args, &server.options))
        return 1;
    if (parse_only) {
        printf("%" PRIu64 "\n", server.options.hold_us);
        return 0;
    }

    for (size_t i = 0; i < sizeof(frames); ++i)
        frames[i] = (unsigned char)(i + 1);
    server.connections = calloc(2, sizeof(*server.connections));
    assert(server.connections && create_wait_set(&server));
    for (unsigned int i = 0; i < 2; ++i) {
        server.connections[i].fd = PEER_FD + (int)i;
        assert(change_registration(&server, i, true));
        ++server.accepted;
        ++server.registered;
    }
    assert(serve(&server) == (scenario == ECHO));
    unsigned int expected_sleeps = scenario == ECHO ? 3 : scenario == TERMINAL ? 0 : 1;
    assert(sleeps == (server.options.hold_us ? expected_sleeps : 0));
    assert(releases == (server.options.mode == BORROW && scenario != TERMINAL ? batches : 0));
    assert(lease == (scenario == RELEASE_ERROR));
    assert(cleanup(&server) && !lease && closed == 3);
    assert(report_lease_stats(&server));
    return 0;
}
"""


def run_case(program, scenario, mode, hold):
    env = os.environ.copy()
    env.pop("JUNCTION_HOLD_US", None)
    if hold is not None:
        env["JUNCTION_HOLD_US"] = hold
    return subprocess.run(
        [program, scenario, mode], env=env, capture_output=True, text=True, timeout=5
    )


def check_parser(program):
    for hold in (None, "0", "1", "1000", "0007"):
        result = run_case(program, "parse", "borrow", hold)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(int(hold or "0")), result.stdout
    for hold in ("", "-1", "+1", " 1", "1\n", "1.0", "0x1", "1001", "18446744073709551616"):
        result = run_case(program, "parse", "native", hold)
        assert result.returncode == 1 and "JUNCTION_HOLD_US" in result.stderr, result


def check_batches(program):
    # Each row describes acquired data batches, records, payload bytes, peak
    # payload, peak borrowed backing, and completed measured echoes.
    expected = {
        "echo": (2, 3, 192, 109, 384, 3),
        "terminal": (0, 1, 0, 0, 0, 0),
        "mixed": (1, 2, 64, 64, 192, 0),
        "send-error": (1, 1, 64, 64, 192, 0),
        "sleep-error": (1, 1, 64, 64, 192, 0),
        "release-error": (1, 1, 64, 64, 192, 1),
    }
    for scenario, (batches, records, size, payload, backing, served) in expected.items():
        modes = ("borrow",) if scenario == "release-error" else ("native", "borrow")
        for mode in modes:
            holds = ("0", "1000") if scenario == "echo" else ("17",)
            for hold in holds:
                result = run_case(program, scenario, mode, hold)
                assert result.returncode == 0, result.stderr
                prefix = "LEASE_STATS "
                lines = [line for line in result.stderr.splitlines() if line.startswith(prefix)]
                assert len(lines) == 1, result.stderr
                actual = json.loads(lines[0][len(prefix):])
                assert actual == {
                    "mode": mode,
                    "hold_us": int(hold),
                    "data_batches": batches,
                    "records": records,
                    "bytes": size,
                    "max_batch_payload": payload,
                    "max_batch_backing": backing if mode == "borrow" else 0,
                    "outstanding_at_end": 0,
                    "release_calls": batches if mode == "borrow" else 0,
                    "served": served,
                }, (scenario, actual)


def main():
    here = Path(__file__).resolve().parent
    with TemporaryDirectory(prefix="check-borrow-echo-") as directory:
        tmp = Path(directory)
        (tmp / "sys").mkdir()
        (tmp / "junction/net").mkdir(parents=True)
        (tmp / "sys/epoll.h").write_text(EPOLL_HEADER)
        (tmp / "junction/net/wait_recv.h").write_text(WAIT_HEADER)
        (tmp / "harness.c").write_text(HARNESS)
        program = tmp / "harness"
        # The listener is unused by the harness. Darwin lacks Linux's socket type flag.
        platform_flags = []
        if os.uname().sysname == "Darwin":
            platform_flags = ["-D_DARWIN_C_SOURCE", "-DSOCK_NONBLOCK=0"]
        subprocess.run(
            ["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-pedantic",
             *platform_flags,
             "-I", tmp, "-I", here, tmp / "harness.c", "-o", program],
            check=True, timeout=30,
        )
        check_parser(program)
        check_batches(program)
    print("borrow echo parser, framing, holds, accounting and cleanup passed")


if __name__ == "__main__":
    main()

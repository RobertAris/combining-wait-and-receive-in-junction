#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif

/* Build with the borrowed Junction header and run inside patched Junction.
 * Usage: test_guest IPV4 PORT (peer connects to the same port).
 */
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <poll.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#include "junction/net/wait_recv.h"

enum {
    BYTE_BUDGET = 3,
    SENTINEL = 0xa5,
    IO_US = 5000000,
    ACCEPT_US = 10000000,
    RUN_US = 30000000,
    STALE_US = 20000,
};

// One thread owns the listener, accepted sockets, set, and all receives.
static struct {
    const char *name;
    int listener, data, control, set;
    int64_t deadline;
    uint64_t cookie;
    unsigned char copy_buffer[16];
} test = { .name = "setup", .listener = -1, .data = -1, .control = -1, .set = -1 };

static void cleanup(void)
{
    // Closing the set first detaches the socket even if a check failed in a lease.
    if (test.set >= 0)
        close(test.set);
    if (test.data >= 0)
        close(test.data);
    if (test.control >= 0)
        close(test.control);
    if (test.listener >= 0)
        close(test.listener);
}

static _Noreturn void fail(const char *format, ...)
{
    va_list args;
    fprintf(stderr, "FAIL %s: ", test.name);
    va_start(args, format);
    vfprintf(stderr, format, args);
    va_end(args);
    fputc('\n', stderr);
    exit(EXIT_FAILURE);
}

static _Noreturn void system_fail(const char *operation)
{
    fail("%s: %s", operation, strerror(errno));
}

static void expect(const char *operation, int64_t actual, int64_t expected)
{
    if (actual != expected)
        fail("%s returned %" PRId64 ", expected %" PRId64,
             operation, actual, expected);
}

static void close_checked(int *fd, const char *operation)
{
    int result = close(*fd);
    *fd = -1;
    if (result != 0)
        system_fail(operation);
}

static int64_t now_us(void)
{
    struct timespec time;
    if (clock_gettime(CLOCK_MONOTONIC, &time) != 0)
        system_fail("clock_gettime");
    return (int64_t)time.tv_sec * 1000000 + time.tv_nsec / 1000;
}

static int64_t deadline_after(int64_t timeout_us)
{
    int64_t deadline = now_us() + timeout_us;
    return deadline < test.deadline ? deadline : test.deadline;
}

static int64_t time_left(int64_t deadline, const char *operation)
{
    int64_t remaining = deadline - now_us();
    if (remaining <= 0)
        fail("%s timed out", operation);
    return remaining;
}

static short wait_events(int fd, short events, int64_t deadline,
                         const char *operation)
{
    struct pollfd pfd = { .fd = fd, .events = events };
    for (;;) {
        int timeout_ms = (int)((time_left(deadline, operation) + 999) / 1000);
        int n = poll(&pfd, 1, timeout_ms);
        if (n > 0) {
            if (pfd.revents & POLLNVAL)
                fail("%s: invalid fd %d", operation, fd);
            return pfd.revents;
        }
        if (n < 0 && errno != EINTR)
            system_fail(operation);
    }
}

static unsigned char receive_byte(int fd, const char *operation)
{
    int64_t deadline = deadline_after(IO_US);
    for (;;) {
        unsigned char byte;
        wait_events(fd, POLLIN, deadline, operation);
        ssize_t n = recv(fd, &byte, 1, MSG_DONTWAIT);
        if (n == 1)
            return byte;
        if (n == 0)
            fail("%s: unexpected EOF", operation);
        if (errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK)
            system_fail(operation);
    }
}

static void expect_byte(int fd, unsigned char expected, const char *operation)
{
    unsigned char actual = receive_byte(fd, operation);
    if (actual != expected)
        fail("%s: got byte 0x%02x, expected '%c'", operation,
             (unsigned int)actual, expected);
}

static void send_byte(int fd, char byte)
{
    int64_t deadline = deadline_after(IO_US);
    for (;;) {
        wait_events(fd, POLLOUT, deadline, "poll before protocol send");
        ssize_t n = send(fd, &byte, 1, MSG_DONTWAIT | MSG_NOSIGNAL);
        if (n == 1)
            return;
        if (n == 0)
            fail("send marker '%c': no progress", byte);
        if (errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK)
            fail("send marker '%c': %s", byte, strerror(errno));
    }
}

static void accept_role(int *fd, unsigned char role)
{
    int64_t deadline = deadline_after(ACCEPT_US);
    for (;;) {
        wait_events(test.listener, POLLIN, deadline, "poll listener");
        *fd = accept(test.listener, NULL, NULL);
        if (*fd >= 0)
            break;
        if (errno != EINTR && errno != EAGAIN && errno != EWOULDBLOCK)
            system_fail("accept");
    }
    expect_byte(*fd, role, "connection role");
}

static void register_data(uint64_t cookie)
{
    long set = junction_wait_recv_create(BYTE_BUDGET);
    if (set < 0)
        fail("create set returned %ld", set);
    test.set = (int)set;
    test.cookie = cookie;
    memset(test.copy_buffer, SENTINEL, sizeof(test.copy_buffer));
    expect("add socket", junction_wait_recv_add(test.set, test.data,
           test.copy_buffer, sizeof(test.copy_buffer), cookie), 0);
}

static void finish_data(void)
{
    expect("remove socket", junction_wait_recv_remove(test.set, test.data), 0);
    close_checked(&test.set, "close set");
    send_byte(test.data, 'K');
    close_checked(&test.data, "close data socket");
}

static void check_copy_buffer(void)
{
    for (size_t i = 0; i < sizeof(test.copy_buffer); ++i) {
        if (test.copy_buffer[i] != SENTINEL)
            fail("caller copy buffer changed at byte %zu", i);
    }
}

static struct junction_wait_recv_span borrow_one(void)
{
    struct junction_wait_recv_span span = {0};
    int64_t timeout = time_left(deadline_after(IO_US), "borrow deadline");
    expect("borrow record count", junction_wait_recv_borrow(test.set, &span, 1,
           timeout), 1);
    if (span.user_data != test.cookie)
        fail("borrow cookie %" PRIu64 ", expected %" PRIu64,
             span.user_data, test.cookie);
    check_copy_buffer();
    return span;
}

static size_t check_data(const struct junction_wait_recv_span *span,
                         const char *expected, size_t remaining)
{
    if (span->result <= 0 || span->result > BYTE_BUDGET ||
        (uint64_t)span->result > remaining)
        fail("span length %" PRId64 " with %zu bytes left (budget %d)",
             span->result, remaining, BYTE_BUDGET);
    size_t length = (size_t)span->result;
    if (!span->data || span->backing_bytes < length)
        fail("invalid data span: length %zu, backing %" PRIu64,
             length, span->backing_bytes);
    if (memcmp(span->data, expected, length) != 0)
        fail("span bytes differ from expected stream at %zu bytes remaining",
             remaining);
    return length;
}

static void release_data(void)
{
    expect("release lease", junction_wait_recv_release(test.set), 0);
    check_copy_buffer();
}

static size_t receive_payload(const char *bytes, size_t length)
{
    size_t largest = 0;
    for (size_t offset = 0; offset < length;) {
        struct junction_wait_recv_span span = borrow_one();
        size_t received = check_data(&span, bytes + offset, length - offset);
        release_data();
        if (received > largest)
            largest = received;
        offset += received;
    }
    return largest;
}

static void expect_terminal(int64_t result)
{
    struct junction_wait_recv_span span = borrow_one();
    expect("terminal result", span.result, result);
    if (span.data || span.backing_bytes)
        fail("terminal record contains a data span");
    expect("terminal record is one-shot",
           junction_wait_recv_borrow(test.set, &span, 1, 0), 0);
}

static void partials_and_busy(void)
{
    static const char payload[] = "abcdefghijk";
    test.name = "partials_hold_busy_release";
    accept_role(&test.data, 'L');
    register_data(101);
    send_byte(test.data, 'R');

    struct junction_wait_recv_span held = borrow_one(), other = {0};
    struct junction_wait_recv_result copied = {0};
    check_data(&held, "q", 1);
    expect("borrow while held", junction_wait_recv_borrow(test.set, &other, 1, 0),
           -EBUSY);
    expect("copied wait while held", junction_wait_recv(test.set, &copied, 1, 0),
           -EBUSY);
    expect("remove while held", junction_wait_recv_remove(test.set, test.data),
           -EBUSY);
    check_data(&held, "q", 1);
    check_copy_buffer();
    release_data();
    expect("release empty set", junction_wait_recv_release(test.set), -ENOENT);

    send_byte(test.data, 'S');
    // The one-byte phase covers a short span regardless of packet boundaries.
    // Require a full-budget span in the larger write to cover both lengths.
    size_t largest = receive_payload(payload, sizeof(payload) - 1);
    expect("largest span from larger write", (int64_t)largest, BYTE_BUDGET);
    expect("payload fully drained",
           junction_wait_recv_borrow(test.set, &other, 1, 0), 0);
    finish_data();
}

static void stale_and_fin(void)
{
    static const char payload[] = "fin-tail";
    test.name = "stale_timeout_data_fin";
    accept_role(&test.data, 'F');
    register_data(102);
    send_byte(test.data, 'R');
    // This same owner drains the ready byte to leave a stale notification.
    expect_byte(test.data, 'x', "drain stale-ready byte");

    struct junction_wait_recv_span span = {0};
    int64_t before = now_us();
    expect("stale borrowed wait", junction_wait_recv_borrow(test.set, &span, 1,
           STALE_US), 0);
    int64_t elapsed = now_us() - before;
    if (elapsed < 15000 || elapsed > 1000000)
        fail("stale 20 ms wait took %" PRId64 " us", elapsed);
    check_copy_buffer();

    send_byte(test.data, 'S');
    receive_payload(payload, sizeof(payload) - 1);
    expect_terminal(0);
    finish_data();
}

static void close_held_set(void)
{
    static const char payload[] = "close!";
    test.name = "close_while_borrowed";
    accept_role(&test.data, 'C');
    register_data(103);
    send_byte(test.data, 'R');

    struct junction_wait_recv_span span = borrow_one();
    size_t received = check_data(&span, payload, sizeof(payload) - 1);
    close_checked(&test.set, "close set with outstanding lease");
    check_copy_buffer();
    // The span's lifetime ended. Reuse the socket with a fresh set and cookie.
    register_data(104);
    receive_payload(payload + received, sizeof(payload) - 1 - received);
    finish_data();
}

static void reset_while_held(void)
{
    test.name = "reset_while_borrowed";
    accept_role(&test.data, 'D');
    accept_role(&test.control, 'X');
    register_data(105);
    send_byte(test.control, 'R');

    struct junction_wait_recv_span held = borrow_one();
    check_data(&held, "z", 1);
    // Acknowledge verified payload before the peer can discard any TCP data.
    send_byte(test.control, 'A');
    expect_byte(test.control, 'T', "peer completed abortive close");
    // Control traffic can arrive before the reset. Observe the data socket's
    // terminal notification without recv or SO_ERROR. Caladan sets POLLHUP
    // on connection failure. The later borrowed result must be exactly -ECONNRESET.
    short events = wait_events(test.data, POLLERR | POLLHUP, deadline_after(IO_US),
                               "poll for data socket reset");
    if (!(events & (POLLERR | POLLHUP)))
        fail("data socket reset poll flags 0x%x omit both POLLHUP and POLLERR", (unsigned int)events);
    check_data(&held, "z", 1);
    check_copy_buffer();
    release_data();
    expect_terminal(-ECONNRESET);
    expect("remove reset socket", junction_wait_recv_remove(test.set, test.data), 0);
    close_checked(&test.set, "close set");
    close_checked(&test.data, "close reset socket");
    send_byte(test.control, 'K');
    close_checked(&test.control, "close reset control socket");
}

int main(int argc, char **argv)
{
    struct sockaddr_in address = { .sin_family = AF_INET };
    if (argc != 3 || inet_pton(AF_INET, argv[1], &address.sin_addr) != 1 ||
        !argv[2][0] || strspn(argv[2], "0123456789") != strlen(argv[2])) {
        fprintf(stderr, "Usage: test_guest IPV4 PORT (1-65535)\n");
        return 2;
    }
    long port = strtol(argv[2], NULL, 10);
    if (port < 1 || port > 65535) {
        fprintf(stderr, "Invalid port: %s\n", argv[2]);
        return 2;
    }
    address.sin_port = htons((unsigned short)port);

    if (atexit(cleanup) != 0)
        fail("could not register fd cleanup");
    test.listener = socket(AF_INET, SOCK_STREAM, 0);
    if (test.listener < 0)
        system_fail("socket listener");
    if (fcntl(test.listener, F_SETFL, O_NONBLOCK) < 0)
        system_fail("make listener nonblocking");
    if (bind(test.listener, (struct sockaddr *)&address, sizeof(address)) != 0)
        system_fail("bind listener");
    if (listen(test.listener, 4) != 0)
        system_fail("listen");
    test.deadline = now_us() + RUN_US;
    fprintf(stderr, "LISTENING %ld\n", port);
    fflush(stderr);

    partials_and_busy();
    stale_and_fin();
    close_held_set();
    reset_while_held();
    test.name = "teardown";
    close_checked(&test.listener, "close listener");
    puts("{\"status\":\"PASS\",\"cases\":[\"partials_hold_busy_release\","
         "\"stale_timeout_data_fin\",\"close_while_borrowed\",\"reset_while_borrowed\"]}");
    return EXIT_SUCCESS;
}

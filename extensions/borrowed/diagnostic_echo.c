#define _POSIX_C_SOURCE 200809L

#include <arpa/inet.h>
#include <errno.h>
#include <inttypes.h>
#include <limits.h>
#include <poll.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <time.h>
#include <unistd.h>

#include "junction/net/wait_recv.h"

enum {
    MAX_CONNECTIONS = 256,
    RECEIVE_SIZE = 4096,
    BATCH_SIZE = JUNCTION_WAIT_RECV_MAX_RESULTS,
    SEND_TIMEOUT_SECONDS = 5,
    SETUP_TIMEOUT_SECONDS = 30,
    TEARDOWN_TIMEOUT_SECONDS = 10,
    US_PER_SECOND = 1000000,
    MAX_HOLD_US = 1000,
};

enum mode { DIRECT, WRAPPER, NATIVE, BORROW, MODE_COUNT };
static const char *const mode_names[] = {"direct", "wrapper", "native", "borrow"};

struct options {
    struct sockaddr_in address;
    enum mode mode;
    size_t frame_size;
    unsigned int registered;
    uint64_t warmup;
    uint64_t count;
    uint64_t hold_us;
};

struct connection {
    int fd;
    size_t pending;
    unsigned char received[RECEIVE_SIZE];
    unsigned char fragment[RECEIVE_SIZE];
};

struct lease_stats {
    uint64_t data_batches;
    uint64_t records;
    uint64_t bytes;
    uint64_t max_batch_payload;
    uint64_t max_batch_backing;
    uint64_t release_calls;
    bool outstanding;
};

struct server {
    struct options options;
    struct connection *connections;
    int listener;
    int wait_fd;
    unsigned int accepted;
    unsigned int registered;
    uint64_t warmup_completed;
    uint64_t measured_completed;
    uint64_t cpu_start_ns;
    uint64_t cpu_end_ns;
    struct lease_stats leases;
};

static bool parse_uint(const char *value, uint64_t *result)
{
    if (!*value || value[strspn(value, "0123456789")] != '\0')
        return false;
    errno = 0;
    uintmax_t number = strtoumax(value, NULL, 10);
    if (errno || number > UINT64_MAX)
        return false;
    *result = (uint64_t)number;
    return true;
}

static bool parse_options(int argc, char **argv, struct options *options)
{
    enum { BIND, PORT, REGISTERED, MODE, SIZE, WARMUP, COUNT, OPTION_COUNT };
    static const char *const names[] = {
        "--bind", "--port", "--registered", "--mode", "--size", "--warmup", "--count",
    };
    const char *values[OPTION_COUNT] = {0};
    if (argc != 1 + 2 * OPTION_COUNT)
        return false;
    for (int i = 1; i < argc; i += 2) {
        int option = 0;
        while (option < OPTION_COUNT && strcmp(argv[i], names[option]) != 0)
            ++option;
        if (option == OPTION_COUNT || values[option])
            return false;
        values[option] = argv[i + 1];
    }

    uint64_t port, registered, size;
    if (inet_pton(AF_INET, values[BIND], &options->address.sin_addr) != 1 ||
        !parse_uint(values[PORT], &port) || port > UINT16_MAX ||
        !parse_uint(values[REGISTERED], &registered) || registered == 0 ||
        registered > MAX_CONNECTIONS || !parse_uint(values[SIZE], &size) ||
        (size != 64 && size != RECEIVE_SIZE) ||
        !parse_uint(values[WARMUP], &options->warmup) ||
        !parse_uint(values[COUNT], &options->count) || options->count == 0)
        return false;

    enum mode mode = DIRECT;
    while (mode < MODE_COUNT && strcmp(values[MODE], mode_names[mode]) != 0)
        ++mode;
    if (mode == MODE_COUNT)
        return false;

    const char *hold = getenv("JUNCTION_HOLD_US");
    options->hold_us = 0;
    if (hold && (!parse_uint(hold, &options->hold_us) || options->hold_us > MAX_HOLD_US)) {
        fprintf(stderr, "JUNCTION_HOLD_US must be a decimal integer from 0 to %d\n", MAX_HOLD_US);
        return false;
    }

    options->address.sin_family = AF_INET;
    options->address.sin_port = htons((uint16_t)port);
    options->registered = (unsigned int)registered;
    options->frame_size = (size_t)size;
    options->mode = mode;
    return true;
}

static void report_socket_error(const char *operation, int fd, int error)
{
    fprintf(stderr, "%s on fd %d: %s\n", operation, fd, strerror(error));
}

static void report_native_error(const char *operation, long result)
{
    if (result < 0 && result >= -INT_MAX)
        fprintf(stderr, "%s: %s\n", operation, strerror((int)-result));
    else
        fprintf(stderr, "%s: unexpected return value %ld\n", operation, result);
}

static bool close_fd(int fd)
{
    if (fd < 0 || close(fd) == 0)
        return true;
    report_socket_error("close", fd, errno);
    return false;
}

static bool send_all(int fd, const unsigned char *data, size_t length)
{
    while (length > 0) {
        ssize_t sent = send(fd, data, length, MSG_NOSIGNAL);
        if (sent < 0) {
            if (errno == EINTR)
                continue;
            report_socket_error("send", fd, errno);
            return false;
        }
        if (sent == 0 || (size_t)sent > length) {
            fprintf(stderr, "invalid send length %zd on fd %d\n", sent, fd);
            return false;
        }
        data += sent;
        length -= (size_t)sent;
    }
    return true;
}

static bool configure_send_timeout(int fd)
{
    const struct timeval timeout = {.tv_sec = SEND_TIMEOUT_SECONDS};
    struct timeval actual;
    socklen_t length = sizeof(actual);
    if (setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) < 0) {
        report_socket_error("setsockopt(SO_SNDTIMEO)", fd, errno);
        return false;
    }
    if (getsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &actual, &length) < 0) {
        report_socket_error("getsockopt(SO_SNDTIMEO)", fd, errno);
        return false;
    }
    if (length != sizeof(actual) || actual.tv_sec != timeout.tv_sec ||
        actual.tv_usec != timeout.tv_usec) {
        fprintf(stderr, "send timeout verification failed on fd %d\n", fd);
        return false;
    }
    return true;
}

static int64_t monotonic_us(void)
{
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) < 0) {
        perror("clock_gettime(CLOCK_MONOTONIC)");
        return -1;
    }
    return (int64_t)now.tv_sec * US_PER_SECOND + now.tv_nsec / 1000;
}

static int64_t time_left_us(int fd, int64_t deadline_us)
{
    int64_t now = monotonic_us();
    if (now < 0)
        return -1;
    if (now >= deadline_us) {
        report_socket_error("control deadline", fd, ETIMEDOUT);
        return -1;
    }
    return deadline_us - now;
}

static bool configure_receive_timeout(int fd, int64_t timeout_us)
{
    const struct timeval timeout = {
        .tv_sec = timeout_us / US_PER_SECOND,
        .tv_usec = timeout_us % US_PER_SECOND,
    };
    if (setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) == 0)
        return true;
    report_socket_error("setsockopt(SO_RCVTIMEO)", fd, errno);
    return false;
}

static bool receive_control(int fd, unsigned char expected, int64_t deadline_us)
{
    for (;;) {
        int64_t remaining_us = time_left_us(fd, deadline_us);
        if (remaining_us < 0 || !configure_receive_timeout(fd, remaining_us))
            return false;
        unsigned char token;
        ssize_t received = recv(fd, &token, 1, 0);
        if (received < 0) {
            if (errno == EINTR)
                continue;
            int error = errno;
            fprintf(stderr, "receive %c on fd %d: %s\n", expected, fd,
                    error == EAGAIN || error == EWOULDBLOCK ? "control read timed out"
                                                           : strerror(error));
            return false;
        }
        if (received == 0) {
            fprintf(stderr, "EOF before %c on fd %d\n", expected, fd);
            return false;
        }
        if (token != expected) {
            fprintf(stderr, "expected %c on fd %d, received 0x%02x\n",
                    expected, fd, (unsigned int)token);
            return false;
        }
        return time_left_us(fd, deadline_us) > 0;
    }
}

static bool phase_marker(const char *marker)
{
    if (fprintf(stderr, "%s\n", marker) >= 0 && fflush(stderr) == 0)
        return true;
    perror("write phase marker");
    return false;
}

static bool read_cpu_ns(uint64_t *value)
{
    const uint64_t ns_per_second = UINT64_C(1000000000);
    struct timespec now;
    if (clock_gettime(CLOCK_THREAD_CPUTIME_ID, &now) < 0) {
        perror("clock_gettime(CLOCK_THREAD_CPUTIME_ID)");
        return false;
    }
    if (now.tv_sec < 0 || now.tv_nsec < 0 ||
        (uint64_t)now.tv_nsec >= ns_per_second ||
        (uint64_t)now.tv_sec > (UINT64_MAX - (uint64_t)now.tv_nsec) / ns_per_second) {
        fputs("invalid thread CPU clock value\n", stderr);
        return false;
    }
    *value = (uint64_t)now.tv_sec * ns_per_second + (uint64_t)now.tv_nsec;
    return true;
}

static bool create_wait_set(struct server *server)
{
    if (server->options.mode == NATIVE || server->options.mode == BORROW) {
        long fd = junction_wait_recv_create(RECEIVE_SIZE);
        if (fd < 0 || fd > INT_MAX) {
            report_native_error("junction_wait_recv_create", fd);
            return false;
        }
        server->wait_fd = (int)fd;
    } else {
        server->wait_fd = epoll_create1(EPOLL_CLOEXEC);
        if (server->wait_fd < 0) {
            perror("epoll_create1");
            return false;
        }
    }
    return true;
}

static bool change_registration(struct server *server, unsigned int index,
                                bool add)
{
    struct connection *connection = &server->connections[index];
    if (server->options.mode == NATIVE || server->options.mode == BORROW) {
        long rc;
        do {
            rc = add ? junction_wait_recv_add(server->wait_fd, connection->fd,
                                            connection->received, RECEIVE_SIZE, index)
                     : junction_wait_recv_remove(server->wait_fd, connection->fd);
        } while (rc == -EINTR);
        if (rc == 0)
            return true;
        report_native_error(add ? "junction_wait_recv_add" : "junction_wait_recv_remove",
                            rc);
        return false;
    }

    struct epoll_event event = {.events = EPOLLIN | EPOLLRDHUP, .data.u64 = index};
    int rc;
    do {
        rc = epoll_ctl(server->wait_fd, add ? EPOLL_CTL_ADD : EPOLL_CTL_DEL,
                       connection->fd, add ? &event : NULL);
    } while (rc < 0 && errno == EINTR);
    if (rc == 0)
        return true;
    report_socket_error(add ? "epoll_ctl(ADD)" : "epoll_ctl(DEL)", connection->fd,
                        errno);
    return false;
}

static bool start_listening(struct server *server)
{
    int fd = socket(AF_INET, SOCK_STREAM | SOCK_NONBLOCK, 0);
    if (fd < 0) {
        perror("socket");
        return false;
    }
    server->listener = fd;
    const int reuse = 1;
    if (setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse)) < 0) {
        perror("setsockopt(SO_REUSEADDR)");
        return false;
    }
    struct sockaddr_in address = server->options.address;
    socklen_t length = sizeof(address);
    if (bind(fd, (const struct sockaddr *)&address, length) < 0) {
        perror("bind");
        return false;
    }
    if (listen(fd, (int)server->options.registered) < 0) {
        perror("listen");
        return false;
    }
    if (getsockname(fd, (struct sockaddr *)&address, &length) < 0) {
        perror("getsockname");
        return false;
    }
    if (length != sizeof(address) || address.sin_family != AF_INET ||
        address.sin_port == 0) {
        fputs("invalid listening address from getsockname\n", stderr);
        return false;
    }
    if (fprintf(stderr, "LISTENING %u\n", (unsigned int)ntohs(address.sin_port)) < 0 ||
        fflush(stderr) != 0) {
        perror("write listening port");
        return false;
    }
    return true;
}

static int accept_connection(int listener, int64_t deadline_us)
{
    // Junction's TCP accept does not honor SO_RCVTIMEO on the listener.
    for (;;) {
        int64_t remaining_us = time_left_us(listener, deadline_us);
        if (remaining_us < 0)
            return -1;
        struct pollfd ready = {.fd = listener, .events = POLLIN};
        int result = poll(&ready, 1, (int)((remaining_us + 999) / 1000));
        if (result == 0 || (result < 0 && errno == EINTR))
            continue;
        if (result < 0) {
            perror("poll listening socket");
            return -1;
        }
        if (!(ready.revents & POLLIN)) {
            fprintf(stderr, "unexpected listening socket events 0x%x\n",
                    (unsigned int)ready.revents);
            return -1;
        }
        int fd = accept(listener, NULL, NULL);
        if (fd >= 0)
            return fd;
        if (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) {
            perror("accept");
            return -1;
        }
    }
}

static bool prepare_server(struct server *server)
{
    server->connections = calloc(server->options.registered, sizeof(*server->connections));
    if (!server->connections) {
        perror("allocate connections");
        return false;
    }
    if (!start_listening(server) || !create_wait_set(server))
        return false;

    int64_t start_us = monotonic_us();
    if (start_us < 0)
        return false;
    int64_t deadline_us = start_us + SETUP_TIMEOUT_SECONDS * US_PER_SECOND;
    for (unsigned int index = 0; index < server->options.registered; ++index) {
        int fd = accept_connection(server->listener, deadline_us);
        if (fd < 0)
            return false;
        server->connections[index].fd = fd;
        ++server->accepted;
        if (!configure_send_timeout(fd) || !receive_control(fd, 'H', deadline_us) ||
            !configure_receive_timeout(fd, 0) || !change_registration(server, index, true))
            return false;
        ++server->registered;
    }
    int listener = server->listener;
    server->listener = -1;
    if (!close_fd(listener))
        return false;

    const unsigned char ready = 'R';
    if (!send_all(server->connections[0].fd, &ready, 1))
        return false;
    // With zero warm-up, sample at the ready barrier before serving data.
    return server->options.warmup != 0 ||
           (phase_marker("MEASURE_START") && read_cpu_ns(&server->cpu_start_ns));
}

static bool detach_receivers(struct server *server)
{
    // Remove in reverse order so registered remains the live prefix on error.
    while (server->registered > 0) {
        if (!change_registration(server, server->registered - 1, false))
            return false;
        --server->registered;
    }
    return true;
}

static bool finish_server(const struct server *server)
{
    int64_t start_us = monotonic_us();
    if (start_us < 0)
        return false;
    int64_t deadline_us = start_us + TEARDOWN_TIMEOUT_SECONDS * US_PER_SECOND;
    // A missing or wrong Q prevents any K. Cleanup closes the peers on failure.
    for (unsigned int i = 0; i < server->accepted; ++i) {
        if (!receive_control(server->connections[i].fd, 'Q', deadline_us))
            return false;
    }
    const unsigned char acknowledged = 'K';
    for (unsigned int i = 0; i < server->accepted; ++i) {
        if (!send_all(server->connections[i].fd, &acknowledged, 1))
            return false;
    }
    return true;
}

static bool cleanup(struct server *server)
{
    bool removed = detach_receivers(server);
    bool wait_closed = close_fd(server->wait_fd);
    bool ok = removed && wait_closed;
    // Destroying the wait set also retires any lease left by a failed release.
    if (wait_closed)
        server->leases.outstanding = false;
    // Destroying the wait set releases any registrations that failed removal.
    // If both operations fail, leave those sockets and buffers live until exit.
    if (removed || wait_closed) {
        for (unsigned int i = 0; i < server->accepted; ++i) {
            if (!close_fd(server->connections[i].fd))
                ok = false;
        }
        free(server->connections);
    }
    return close_fd(server->listener) && ok;
}

static bool echo_frame(struct server *server, int fd, const unsigned char *frame)
{
    bool warming = server->warmup_completed < server->options.warmup;
    uint64_t *completed = warming ? &server->warmup_completed : &server->measured_completed;
    uint64_t target = warming ? server->options.warmup : server->options.count;
    if (*completed >= target) {
        fprintf(stderr, "extra frame on fd %d after reaching the request target\n", fd);
        return false;
    }
    bool last = *completed == target - 1;

    // Bracket guest sampling with host markers. The host start marker leads
    // the final warm-up send so its stdio cost stays outside the guest interval.
    if (warming && last && !phase_marker("MEASURE_START"))
        return false;
    if (!send_all(fd, frame, server->options.frame_size))
        return false;
    if (last) {
        bool sampled = read_cpu_ns(warming ? &server->cpu_start_ns : &server->cpu_end_ns);
        ++*completed;
        return sampled && (warming || phase_marker("MEASURE_END"));
    }
    ++*completed;
    return true;
}

static bool consume_result(struct server *server, uint32_t index, int64_t result,
                           const unsigned char *data)
{
    if (result > RECEIVE_SIZE || result < -INT_MAX || (result > 0 && !data)) {
        fprintf(stderr, "invalid receive result on connection %" PRIu32 ": %" PRId64 "\n",
                index, result);
        return false;
    }
    struct connection *connection = &server->connections[index];
    if (result <= 0) {
        // All reads in this batch precede its sends, including the final send.
        fprintf(stderr, "connection %" PRIu32 " ended before the request target: %s"
                        " (%zu bytes of a partial frame)\n",
                index, result == 0 ? "EOF" : strerror((int)-result), connection->pending);
        return false;
    }

    const size_t frame_size = server->options.frame_size;
    size_t left = (size_t)result;
    if (connection->pending) {
        size_t take = frame_size - connection->pending;
        if (take > left)
            take = left;
        memcpy(connection->fragment + connection->pending, data, take);
        connection->pending += take;
        if (connection->pending < frame_size)
            return true;
        if (!echo_frame(server, connection->fd, connection->fragment))
            return false;
        connection->pending = 0;
        data += take;
        left -= take;
    }
    while (left >= frame_size) {
        if (!echo_frame(server, connection->fd, data))
            return false;
        data += frame_size;
        left -= frame_size;
    }
    if (left) {
        memcpy(connection->fragment, data, left);
        connection->pending = left;
    }
    return true;
}

static int wait_epoll(const struct server *server, struct epoll_event *events)
{
    int count;
    do {
        count = epoll_wait(server->wait_fd, events, BATCH_SIZE, -1);
    } while (count < 0 && errno == EINTR);
    if (count < 0) {
        perror("epoll_wait");
        return -1;
    }
    if (count == 0 || count > BATCH_SIZE) {
        fprintf(stderr, "invalid epoll batch size %d\n", count);
        return -1;
    }
    return count;
}

static bool receive_epoll(const struct server *server, uint32_t index, ssize_t *length)
{
    if (index >= server->registered) {
        fprintf(stderr, "invalid epoll connection index %" PRIu32 "\n", index);
        return false;
    }
    struct connection *connection = &server->connections[index];
    // The read resolves data, EOF and error even for HUP or ERR readiness.
    // An interrupted read is suppressed like stale readiness. LT will report
    // the socket again if ready, preserving one receive attempt per batch.
    ssize_t received = recv(connection->fd, connection->received, RECEIVE_SIZE, MSG_DONTWAIT);
    *length = received < 0 ? -errno : received;
    return true;
}

static bool transient_read(ssize_t length)
{
    return length == -EAGAIN || length == -EWOULDBLOCK || length == -EINTR;
}

static bool direct_batch(struct server *server)
{
    struct epoll_event events[BATCH_SIZE];
    ssize_t lengths[BATCH_SIZE];
    int count = wait_epoll(server, events);
    if (count < 0)
        return false;
    for (int i = 0; i < count; ++i) {
        if (!receive_epoll(server, events[i].data.u32, &lengths[i]))
            return false;
    }
    for (int i = 0; i < count; ++i) {
        uint32_t index = events[i].data.u32;
        if (!transient_read(lengths[i]) &&
            !consume_result(server, index, lengths[i], server->connections[index].received))
            return false;
    }
    return true;
}

static int wrapper_wait(const struct server *server,
                        struct junction_wait_recv_result *results)
{
    struct epoll_event events[BATCH_SIZE];
    int count = wait_epoll(server, events);
    if (count < 0)
        return -1;
    int ready = 0;
    for (int i = 0; i < count; ++i) {
        uint32_t index = events[i].data.u32;
        ssize_t length;
        if (!receive_epoll(server, index, &length))
            return -1;
        if (!transient_read(length)) {
            results[ready].user_data = index;
            results[ready++].result = length;
        }
    }
    return ready;
}

static bool consume_wait_result(struct server *server, uint64_t cookie, int64_t result,
                                bool borrowed, const unsigned char *data)
{
    if (cookie >= server->registered) {
        fprintf(stderr, "invalid receive cookie %" PRIu64 "\n", cookie);
        return false;
    }
    if (!borrowed)
        data = server->connections[cookie].received;
    return consume_result(server, (uint32_t)cookie, result, data);
}

static bool wrapper_batch(struct server *server)
{
    struct junction_wait_recv_result results[BATCH_SIZE];
    int count = wrapper_wait(server, results);
    if (count < 0)
        return false;
    for (int i = 0; i < count; ++i) {
        if (!consume_wait_result(server, results[i].user_data, results[i].result, false, NULL))
            return false;
    }
    return true;
}

static bool hold_batch(uint64_t hold_us)
{
    if (hold_us == 0)
        return true;
    // Linux nanosleep uses monotonic time for relative waits.
    struct timespec delay = {.tv_nsec = (long)hold_us * 1000};
    while (nanosleep(&delay, &delay) < 0) {
        if (errno == EINTR)
            continue;
        perror("nanosleep");
        return false;
    }
    return true;
}

static bool release_batch(struct server *server)
{
    ++server->leases.release_calls;
    long rc = junction_wait_recv_release(server->wait_fd);
    if (rc != 0) {
        report_native_error("junction_wait_recv_release", rc);
        return false;
    }
    server->leases.outstanding = false;
    return true;
}


struct diagnostic_batch {
    uint64_t acquired, hold_start, hold_end, release_start, released;
    uint64_t payload, backing;
    unsigned int small, large;
    bool measured;
};
static struct diagnostic_batch diagnostic_rows[250000];
static size_t diagnostic_count;

static uint64_t diagnostic_clock(void)
{
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC, &t) != 0) {
        perror("diagnostic clock");
        exit(1);
    }
    return (uint64_t)t.tv_sec * UINT64_C(1000000000) + (uint64_t)t.tv_nsec;
}
static bool native_batch(struct server *server)
{
    union {
        struct junction_wait_recv_result copied[BATCH_SIZE];
        struct junction_wait_recv_span spans[BATCH_SIZE];
    } results;
    bool borrowed = server->options.mode == BORROW;
    long count;
    do {
        count = borrowed ? junction_wait_recv_borrow(server->wait_fd, results.spans, BATCH_SIZE, -1)
                         : junction_wait_recv(server->wait_fd, results.copied, BATCH_SIZE, -1);
    } while (count == -EINTR);
    if (count <= 0 || count > BATCH_SIZE) {
        report_native_error(borrowed ? "junction_wait_recv_borrow" : "junction_wait_recv", count);
        // An oversized returned count violates the ABI and may still have acquired a lease.
        if (borrowed && count > BATCH_SIZE) {
            server->leases.outstanding = true;
            release_batch(server);
        }
        return false;
    }

    struct diagnostic_batch d = {.acquired = diagnostic_clock(),
        .measured = server->warmup_completed == server->options.warmup};
    uint64_t payload = 0, backing = 0;
    bool has_data = false;
    for (long i = 0; i < count; ++i) {
        int64_t length = borrowed ? results.spans[i].result : results.copied[i].result;
        if (length > 0) {
            has_data = true;
            payload += (uint64_t)length;
            // Copied receive uses fixed guest buffers. This measures lease backing only.
            backing += borrowed ? results.spans[i].backing_bytes : 0;
            if (borrowed) {
                if (results.spans[i].backing_bytes <= 128) ++d.small;
                else ++d.large;
            }
        }
    }
    struct lease_stats *stats = &server->leases;
    stats->records += (uint64_t)count;
    stats->bytes += payload;
    if (has_data) {
        ++stats->data_batches;
        if (payload > stats->max_batch_payload)
            stats->max_batch_payload = payload;
        if (backing > stats->max_batch_backing)
            stats->max_batch_backing = backing;
    }
    stats->outstanding = borrowed && has_data;
    // Scan the entire batch before consuming so even an early terminal record
    // or framing error leads to release of any data acquired in this batch.
    d.hold_start = diagnostic_clock();
    bool ok = !has_data || hold_batch(server->options.hold_us);
    d.hold_end = diagnostic_clock();
    for (long i = 0; ok && i < count; ++i) {
        uint64_t cookie = borrowed ? results.spans[i].user_data : results.copied[i].user_data;
        int64_t length = borrowed ? results.spans[i].result : results.copied[i].result;
        const unsigned char *data = borrowed && length > 0 ? results.spans[i].data : NULL;
        ok = consume_wait_result(server, cookie, length, borrowed, data);
    }
    d.release_start = diagnostic_clock();
    if (stats->outstanding && !release_batch(server))
        ok = false;
    d.released = diagnostic_clock();
    if (has_data && ok) {
        if (diagnostic_count == sizeof(diagnostic_rows)/sizeof(diagnostic_rows[0])) {
            fputs("diagnostic output capacity exceeded\n", stderr);
            return false;
        }
        d.payload = payload;
        d.backing = backing;
        diagnostic_rows[diagnostic_count++] = d;
    }
    return ok;
}

static bool serve(struct server *server)
{
    while (server->measured_completed < server->options.count) {
        if (server->options.mode == DIRECT) {
            if (!direct_batch(server))
                return false;
        } else if (server->options.mode == WRAPPER) {
            if (!wrapper_batch(server))
                return false;
        } else if (!native_batch(server)) {
            return false;
        }
    }

    for (unsigned int i = 0; i < server->registered; ++i) {
        if (server->connections[i].pending) {
            fprintf(stderr, "connection %u has %zu bytes of a partial frame at completion\n",
                    i, server->connections[i].pending);
            return false;
        }
    }
    if (server->warmup_completed != server->options.warmup ||
        server->measured_completed != server->options.count ||
        server->cpu_end_ns < server->cpu_start_ns) {
        fputs("inconsistent request counts or thread CPU clock samples\n", stderr);
        return false;
    }
    return true;
}

static bool report_lease_stats(const struct server *server)
{
    for (size_t j=0; j<diagnostic_count; ++j) {
        const struct diagnostic_batch *d = &diagnostic_rows[j];
        if (fprintf(stderr, "DIAG,%d,%u,%u,%" PRIu64 ",%" PRIu64 ",%" PRIu64
                ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 "\n",
                d->measured, d->small, d->large, d->payload, d->backing, d->acquired,
                d->hold_start, d->hold_end, d->release_start, d->released) < 0)
            return false;
    }
    const struct lease_stats *stats = &server->leases;
    if (fprintf(stderr, "LEASE_STATS {\"mode\":\"%s\",\"hold_us\":%" PRIu64
                        ",\"data_batches\":%" PRIu64 ",\"records\":%" PRIu64
                        ",\"bytes\":%" PRIu64 ",\"max_batch_payload\":%" PRIu64
                        ",\"max_batch_backing\":%" PRIu64 ",\"outstanding_at_end\":%d"
                        ",\"release_calls\":%" PRIu64 ",\"served\":%" PRIu64 "}\n",
                mode_names[server->options.mode], server->options.hold_us, stats->data_batches,
                stats->records, stats->bytes, stats->max_batch_payload, stats->max_batch_backing,
                stats->outstanding, stats->release_calls, server->measured_completed) >= 0 &&
        fflush(stderr) == 0)
        return true;
    perror("write lease stats");
    return false;
}

int main(int argc, char **argv)
{
    struct server server = {.listener = -1, .wait_fd = -1};
    if (!parse_options(argc, argv, &server.options)) {
        fprintf(stderr, "Usage: %s --bind IPv4 --port 0..65535 --registered 1..%d "
                        "--mode direct|wrapper|native|borrow --size 64|4096 --warmup N --count N\n",
                argv[0], MAX_CONNECTIONS);
        return EXIT_FAILURE;
    }

    bool complete = prepare_server(&server) && serve(&server) &&
                    detach_receivers(&server) && finish_server(&server);
    bool cleaned = cleanup(&server);
    bool reported = report_lease_stats(&server);
    if (!cleaned || !complete || !reported) {
        fprintf(stderr, "run failed after %" PRIu64 "/%" PRIu64 " warm-up and %" PRIu64
                        "/%" PRIu64 " measured echoes\n",
                server.warmup_completed, server.options.warmup,
                server.measured_completed, server.options.count);
        return EXIT_FAILURE;
    }

    if (printf("{\"mode\":\"%s\",\"warmup_completed\":%" PRIu64
               ",\"measured_completed\":%" PRIu64 ",\"cpu_start_ns\":%" PRIu64
               ",\"cpu_end_ns\":%" PRIu64 ",\"size\":%zu,\"registered\":%u,\"errors\":0}\n",
               mode_names[server.options.mode], server.warmup_completed,
               server.measured_completed, server.cpu_start_ns, server.cpu_end_ns,
               server.options.frame_size, server.accepted) < 0 || fflush(stdout) != 0) {
        perror("write final report");
        return EXIT_FAILURE;
    }
    return EXIT_SUCCESS;
}

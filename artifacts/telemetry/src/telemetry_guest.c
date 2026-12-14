#define _POSIX_C_SOURCE 200809L

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#include "junction/net/wait_recv.h"

enum {
    STREAMS = 256, ACTIVE = 64, RECORD_SIZE = 64, READ_SIZE = 4096,
    BATCH = JUNCTION_WAIT_RECV_MAX_RESULTS, CONTROL_LIMIT = 192, CLOCK_REPLIES = 32,
    MEASURE_MS = 5000, DRAIN_MS = 4000, ARM_LEAD_MS = 2100,
    SETUP_MS = 30000, CONTROL_MS = 15000, ARM_SEND_MS = 100, CPU_MARGIN_MS = 2,
    MAX_EDGES = MEASURE_MS / 1000 + 2,
    REPORT_CAPACITY = 384 * 1024,
};

#define NS_PER_MS INT64_C(1000000)
#define NS_PER_S INT64_C(1000000000)

_Static_assert(BATCH == 8, "telemetry wait budget must be eight sockets");
_Static_assert(READ_SIZE % RECORD_SIZE == 0, "read budget must contain whole records");

enum phase { SETUP, WARMUP, PRE_ARM, SERVICE, POST_SERVICE, TEARDOWN };
static const char *const phase_name[] = {
    "setup", "warmup", "pre_arm", "service", "post_service", "teardown"
};

struct options {
    struct sockaddr_in address;
    const char *output;
    uint64_t seed, quota[2];
    int64_t measure_ns, drain_ns;
    bool native, diagnostic;
};

struct prefix {
    uint64_t count, digest;
};

struct read_stats {
    uint64_t reads, bytes, records;
};

struct stream {
    int fd;
    bool connected, registered, eof;
    enum phase terminal_phase;
    int receive_errno;
    uint64_t would_block, interrupted;
    struct prefix prefix[2];
    unsigned char buffer[READ_SIZE], fragment[RECORD_SIZE];
    size_t partial;
    const char *invalid;
    unsigned int bad_word;
    uint64_t expected, observed;
    struct read_stats inside, ambiguous;
};

struct bounds {
    uint64_t lower, upper;
};

struct edge {
    int64_t ns;
    struct bounds counts;
};

struct cpu_sample {
    int64_t before, after, value;
};

struct cpu_mark {
    int64_t ns;
    struct cpu_sample before, after;
    bool have_before, have_after;
};

enum { START_CPU, END_CPU, DRAIN_CPU, CPU_MARKS };
enum { INSIDE, START_EDGE, END_EDGE, BOTH_EDGES = START_EDGE | END_EDGE, DIAG_BUCKETS };

struct occupancy {
    uint64_t cardinality[BATCH + 1], dispatches;
    struct read_stats totals;
};

struct queue_readback {
    int64_t before_ns, after_ns;
    size_t parser_partial;
    int bytes, error;
    bool eof;
};

struct server {
    struct options options;
    struct stream streams[STREAMS];
    enum phase phase, first_error_phase;
    const char *first_error;
    int first_errno, first_error_stream;
    unsigned int errors, connected, registered, live, eof;
    int control_listener, data_listener, control, wait_fd;
    unsigned int pre_pings, post_pings;
    bool warmed, armed, service_complete, final_requested, summary_sent;
    uint64_t warmup_count, count;
    int64_t epoch, end, drain_end;
    struct edge edges[MAX_EDGES], drain_edge;
    struct queue_readback queue_depth[MAX_EDGES][ACTIVE];
    bool have_queue_scan[MAX_EDGES];
    size_t edge_count, next_edge;
    bool have_drain_edge;
    struct cpu_mark cpu[CPU_MARKS];
    int64_t last_cpu_ns;
    struct occupancy occupancy[DIAG_BUCKETS];
};

static void failure(struct server *server, const char *what, int error, int stream)
{
    if (server->errors++ == 0) {
        server->first_error = what;
        server->first_errno = error;
        server->first_error_phase = server->phase;
        server->first_error_stream = stream;
    }
}

static int64_t clock_ns(clockid_t clock_id)
{
    struct timespec ts;
    if (clock_gettime(clock_id, &ts) < 0)
        return -1;
    if (ts.tv_sec < 0 || ts.tv_nsec < 0 || ts.tv_nsec >= NS_PER_S ||
        (uint64_t)ts.tv_sec > (uint64_t)(INT64_MAX - ts.tv_nsec) / NS_PER_S) {
        errno = EOVERFLOW;
        return -1;
    }
    return (int64_t)ts.tv_sec * NS_PER_S + ts.tv_nsec;
}

static int64_t deadline_after(int ms)
{
    int64_t now = clock_ns(CLOCK_MONOTONIC);
    if (now < 0)
        return -1;
    if (now > INT64_MAX - ms * NS_PER_MS) {
        errno = EOVERFLOW;
        return -1;
    }
    return now + ms * NS_PER_MS;
}

static int timeout_ms(int64_t now, int64_t deadline)
{
    int64_t left = deadline - now;
    if (left <= 0)
        return 0;
    return (int)((left - 1) / NS_PER_MS + 1);
}

static bool before_deadline(int64_t deadline)
{
    int64_t now = clock_ns(CLOCK_MONOTONIC);
    if (now < 0)
        return false;
    if (now < deadline)
        return true;
    errno = ETIMEDOUT;
    return false;
}

static bool await_fd(int fd, short events, int64_t deadline)
{
    for (;;) {
        int64_t now = clock_ns(CLOCK_MONOTONIC);
        if (now < 0)
            return false;
        if (now >= deadline) {
            errno = ETIMEDOUT;
            return false;
        }
        struct pollfd entry = {.fd = fd, .events = events};
        int rc = poll(&entry, 1, timeout_ms(now, deadline));
        if (rc > 0)
            return before_deadline(deadline);
        if (rc < 0 && errno != EINTR)
            return false;
    }
}

static bool would_block(int error)
{
    return error == EAGAIN || error == EWOULDBLOCK;
}

static int listener(const struct sockaddr_in *address)
{
    int fd = socket(AF_INET, SOCK_STREAM | SOCK_NONBLOCK, 0);
    if (fd < 0)
        return -1;
    const int reuse = 1;
    if (setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse)) == 0 &&
        bind(fd, (const struct sockaddr *)address, sizeof(*address)) == 0 &&
        listen(fd, STREAMS) == 0)
        return fd;
    int error = errno;
    close(fd);
    errno = error;
    return -1;
}

static int accept_before(int fd, int64_t deadline)
{
    while (await_fd(fd, POLLIN, deadline)) {
        int peer = accept(fd, NULL, NULL);
        if (peer >= 0 || (!would_block(errno) && errno != EINTR && errno != ECONNABORTED))
            return peer;
    }
    return -1;
}

static bool receive_exact(int fd, unsigned char *buffer, size_t length, int64_t deadline)
{
    while (length && before_deadline(deadline)) {
        ssize_t rc = recv(fd, buffer, length, MSG_DONTWAIT);
        if (rc > 0) {
            buffer += rc;
            length -= (size_t)rc;
        } else if (rc == 0) {
            errno = ENODATA;  // Orderly control or handshake EOF.
            return false;
        } else if (errno != EINTR && (!would_block(errno) || !await_fd(fd, POLLIN, deadline))) {
            return false;
        }
    }
    return length == 0;
}

static bool send_all(int fd, const char *buffer, size_t length, int64_t deadline)
{
    while (length && before_deadline(deadline)) {
        ssize_t rc = send(fd, buffer, length, MSG_DONTWAIT | MSG_NOSIGNAL);
        if (rc > 0) {
            buffer += rc;
            length -= (size_t)rc;
        } else if (rc == 0) {
            errno = EPIPE;
            return false;
        } else if (errno != EINTR && (!would_block(errno) || !await_fd(fd, POLLOUT, deadline))) {
            return false;
        }
    }
    return length == 0;
}

static bool control_send(struct server *server, const char *line, int64_t deadline)
{
    if (send_all(server->control, line, strlen(line), deadline))
        return true;
    failure(server, "control_send", errno, -1);
    return false;
}

static bool control_line(struct server *server, char line[CONTROL_LIMIT], int64_t deadline)
{
    for (size_t i = 0; i < CONTROL_LIMIT; ++i) {
        unsigned char byte;
        if (!receive_exact(server->control, &byte, 1, deadline)) {
            failure(server, "control_receive", errno, -1);
            return false;
        }
        if (byte == '\n') {
            line[i] = '\0';
            return true;
        }
        if (byte < ' ' || byte > '~') {
            failure(server, "non_ascii_control", EPROTO, -1);
            return false;
        }
        line[i] = (char)byte;
    }
    failure(server, "control_line_too_long", EMSGSIZE, -1);
    return false;
}

static bool open_wait_set(struct server *server)
{
    long rc;
    if (server->options.native) {
        rc = junction_wait_recv_create(READ_SIZE);
    } else {
        rc = epoll_create1(EPOLL_CLOEXEC);
        if (rc < 0)
            rc = -errno;
    }
    if (rc < 0 || rc > INT_MAX) {
        failure(server, "create_wait_set", rc < 0 ? (int)-rc : EOVERFLOW, -1);
        return false;
    }
    server->wait_fd = (int)rc;
    return true;
}

static bool registration(struct server *server, unsigned int id, bool add, int64_t deadline)
{
    struct stream *stream = &server->streams[id];
    long rc;
    do {
        if (server->options.native) {
            rc = add ? junction_wait_recv_add(server->wait_fd, stream->fd, stream->buffer,
                                              sizeof(stream->buffer), id)
                     : junction_wait_recv_remove(server->wait_fd, stream->fd);
        } else {
            struct epoll_event event = {.events = EPOLLIN | EPOLLRDHUP, .data.u64 = id};
            rc = epoll_ctl(server->wait_fd, add ? EPOLL_CTL_ADD : EPOLL_CTL_DEL,
                           stream->fd, add ? &event : NULL);
            if (rc < 0)
                rc = -errno;
        }
    } while (rc == -EINTR && before_deadline(deadline));
    if (rc != 0) {
        failure(server, add ? "register" : "unregister", rc < 0 ? (int)-rc : EIO, (int)id);
        return false;
    }
    stream->registered = add;
    return true;
}

static void close_owned(struct server *server, int *fd, int stream)
{
    if (*fd >= 0) {
        if (close(*fd) < 0)
            failure(server, "close", errno, stream);
        *fd = -1;
    }
}

static bool setup(struct server *server)
{
    int64_t deadline = deadline_after(SETUP_MS);
    if (deadline < 0) {
        failure(server, "setup_clock", errno, -1);
        return false;
    }
    struct sockaddr_in address = server->options.address;
    address.sin_port = htons(ntohs(address.sin_port) + 1);
    server->control_listener = listener(&address);
    if (server->control_listener < 0) {
        failure(server, "control_listen", errno, -1);
        return false;
    }
    server->data_listener = listener(&server->options.address);
    if (server->data_listener < 0) {
        failure(server, "data_listen", errno, -1);
        return false;
    }
    server->control = accept_before(server->control_listener, deadline);
    if (server->control < 0) {
        failure(server, "control_accept", errno, -1);
        return false;
    }
    close_owned(server, &server->control_listener, -1);
    if (!open_wait_set(server))
        return false;

    for (unsigned int i = 0; i < STREAMS; ++i) {
        int fd = accept_before(server->data_listener, deadline);
        if (fd < 0) {
            failure(server, "data_accept", errno, -1);
            return false;
        }
        unsigned char hello[5];
        if (!receive_exact(fd, hello, sizeof(hello), deadline)) {
            failure(server, "data_handshake", errno, -1);
            close_owned(server, &fd, -1);
            return false;
        }
        uint32_t id = (uint32_t)hello[1] | (uint32_t)hello[2] << 8 |
                      (uint32_t)hello[3] << 16 | (uint32_t)hello[4] << 24;
        if (hello[0] != 'H' || id >= STREAMS || server->streams[id].connected) {
            failure(server, "invalid_data_handshake", EPROTO, id < STREAMS ? (int)id : -1);
            close_owned(server, &fd, -1);
            return false;
        }
        struct stream *stream = &server->streams[id];
        stream->connected = true;
        stream->fd = fd;
        ++server->connected;
        if (!registration(server, id, true, deadline))
            return false;
        ++server->registered;
        ++server->live;
    }
    close_owned(server, &server->data_listener, -1);
    return control_send(server, "READY\n", deadline);
}

static uint64_t load_le64(const unsigned char *bytes)
{
    // The Linux/Junction x86 target is little-endian. memcpy also permits
    // misaligned records after completing a fragment from the previous read.
    uint64_t word;
    memcpy(&word, bytes, sizeof(word));
    return word;
}

// Profile complete-record validation as a distinct symbol in both receive modes.
__attribute__((noinline))
void telemetry_validate_records(struct stream *stream, struct prefix *prefix,
                                const unsigned char *record, size_t count,
                                uint64_t seed, unsigned int id)
{
    uint64_t sequence = prefix->count;
    uint64_t digest = prefix->digest;
    const uint64_t key = seed ^ id;
    const uint64_t sequence_multiplier = UINT64_C(11400714819323198485);
    const uint64_t payload_multiplier = UINT64_C(6364136223846793005);

    for (size_t i = 0; i < count; ++i, record += RECORD_SIZE) {
        uint64_t actual = load_le64(record);
        uint64_t expected = id;
        unsigned int word = 0;
        const char *invalid = "stream_id";
        if (actual == expected) {
            actual = load_le64(record + 8);
            expected = sequence;
            word = 1;
            invalid = "sequence";
            if (actual == expected) {
                uint64_t base = key ^ (sequence * sequence_multiplier);
                invalid = "payload";
                for (word = 2; word < 8; ++word) {
                    actual = load_le64(record + word * 8);
                    expected = base ^ ((word - 1) * payload_multiplier);
                    if (actual != expected)
                        break;
                }
                if (word == 8) {
                    digest += actual;
                    ++sequence;
                    continue;
                }
            }
        }
        stream->invalid = invalid;
        stream->bad_word = word;
        stream->expected = expected;
        stream->observed = actual;
        break;
    }
    prefix->count = sequence;
    prefix->digest = digest;
}

static uint64_t parse_read(struct server *server, unsigned int id, size_t bytes, bool measured)
{
    struct stream *stream = &server->streams[id];
    struct prefix *prefix = &stream->prefix[measured];
    uint64_t initial = prefix->count;
    uint64_t quota = id < ACTIVE ? server->options.quota[measured] : 0;
    const unsigned char *source = stream->buffer;

    if (stream->partial) {
        size_t take = RECORD_SIZE - stream->partial;
        if (take > bytes)
            take = bytes;
        memcpy(stream->fragment + stream->partial, source, take);
        stream->partial += take;
        source += take;
        bytes -= take;
        if (stream->partial == RECORD_SIZE) {
            stream->partial = 0;
            telemetry_validate_records(stream, prefix, stream->fragment, 1,
                                       server->options.seed, id);
        }
    }
    if (!stream->invalid && bytes) {
        uint64_t remaining = quota - prefix->count;
        size_t full = bytes / RECORD_SIZE;
        if (full > remaining)
            full = (size_t)remaining;
        if (full) {
            telemetry_validate_records(stream, prefix, source, full, server->options.seed, id);
            source += full * RECORD_SIZE;
            bytes -= full * RECORD_SIZE;
        }
        if (!stream->invalid && bytes) {
            if (prefix->count == quota) {
                stream->invalid = "bytes_past_quota";
                stream->observed = bytes;
            } else {
                memcpy(stream->fragment, source, bytes);
                stream->partial = bytes;
            }
        }
    }
    if (stream->invalid) {
        stream->terminal_phase = server->phase;
        failure(server, stream->invalid, EPROTO, (int)id);
    }
    return prefix->count - initial;
}

static long wait_batch(struct server *server, struct junction_wait_recv_result results[BATCH],
                       int ms)
{
    if (server->live == 0) {
        int rc = poll(NULL, 0, ms);
        return rc < 0 ? -errno : 0;
    }
    if (server->options.native)
        return junction_wait_recv(server->wait_fd, results, BATCH, (int64_t)ms * 1000);

    struct epoll_event events[BATCH];
    int n = epoll_wait(server->wait_fd, events, BATCH, ms);
    if (n < 0)
        return -errno;
    for (int i = 0; i < n; ++i) {
        uint64_t id = events[i].data.u64;
        if (id >= STREAMS || !server->streams[id].registered)
            return -EIO;
        struct stream *stream = &server->streams[id];
        // One nonblocking copy even for HUP/ERR. It may return payload ahead of EOF.
        ssize_t rc = recv(stream->fd, stream->buffer, READ_SIZE, MSG_DONTWAIT);
        results[i] = (struct junction_wait_recv_result){id, rc < 0 ? -errno : rc};
    }
    return n;
}

static bool terminal_read(struct server *server, unsigned int id, int error, bool measured)
{
    struct stream *stream = &server->streams[id];
    if (would_block(error)) {
        ++stream->would_block;
        return false;
    }
    if (error == EINTR) {
        ++stream->interrupted;
        return false;
    }
    stream->terminal_phase = server->phase;
    stream->receive_errno = error;
    if (error) {
        failure(server, "data_receive", error, (int)id);
    } else {
        stream->eof = true;
        ++server->eof;
        if (stream->partial) {
            stream->invalid = "partial_record_eof";
            failure(server, stream->invalid, EPROTO, (int)id);
        } else if (!measured) {
            failure(server, "eof_before_service", ENODATA, (int)id);
        }
    }
    return true;
}

static void observe_edges(struct server *server, int64_t pre, int64_t post, uint64_t prior)
{
    // All previous dispatches finished before each as-yet-unobserved edge.
    // post == edge is outside the half-open prefix.
    while (server->next_edge < server->edge_count &&
           post >= server->edges[server->next_edge].ns) {
        struct edge *edge = &server->edges[server->next_edge++];
        edge->counts = (struct bounds){prior, pre < edge->ns ? server->count : prior};
    }
    if (!server->have_drain_edge && post >= server->drain_end) {
        server->drain_edge.counts =
            (struct bounds){prior, pre < server->drain_end ? server->count : prior};
        server->have_drain_edge = true;
    }
}

static void add_read(struct read_stats *stats, uint64_t bytes, uint64_t records)
{
    ++stats->reads;
    stats->bytes += bytes;
    stats->records += records;
}

static void observe_diagnostic(struct server *server, int64_t pre, int64_t post,
                               const struct junction_wait_recv_result *results,
                               const uint64_t *records, long n)
{
    if (post < server->epoch || pre >= server->end)
        return;
    unsigned int bucket = (pre < server->epoch ? START_EDGE : INSIDE) |
                          (post >= server->end ? END_EDGE : INSIDE);
    struct occupancy *stats = &server->occupancy[bucket];
    size_t distinct = 0;
    // Both wait sets return at most one entry per registered socket.
    for (long i = 0; i < n; ++i) {
        if (results[i].result <= 0)
            continue;
        struct stream *stream = &server->streams[results[i].user_data];
        struct read_stats *socket = bucket == INSIDE ? &stream->inside : &stream->ambiguous;
        add_read(socket, (uint64_t)results[i].result, records[i]);
        add_read(&stats->totals, (uint64_t)results[i].result, records[i]);
        ++distinct;
    }
    if (distinct) {
        ++stats->cardinality[distinct];
        ++stats->dispatches;
    }
}

static bool retire(struct server *server, unsigned int id, int64_t deadline)
{
    if (!registration(server, id, false, deadline))
        return false;
    --server->live;
    close_owned(server, &server->streams[id].fd, (int)id);
    return true;
}

static int dispatch(struct server *server, int64_t deadline, bool nonblocking, int64_t *post)
{
    struct junction_wait_recv_result results[BATCH];
    uint64_t records[BATCH];
    unsigned int terminal[BATCH];
    size_t terminals = 0;
    const bool measured = server->phase == SERVICE;
    const bool diagnostic = measured && server->options.diagnostic;
    uint64_t prior = server->count;
    int64_t pre = clock_ns(CLOCK_MONOTONIC);
    if (pre < 0) {
        failure(server, "pre_wait_clock", errno, -1);
        return -1;
    }
    long n = pre < deadline ? wait_batch(server, results,
                                         nonblocking ? 0 : timeout_ms(pre, deadline)) : 0;
    if (n == -EINTR)
        n = 0;
    if (n < 0 || n > BATCH) {
        failure(server, "data_wait", n < 0 ? (int)-n : EIO, -1);
        return -1;
    }
    for (long i = 0; i < n; ++i) {
        uint64_t id = results[i].user_data;
        int64_t length = results[i].result;
        if (id >= STREAMS || !server->streams[id].registered ||
            length > READ_SIZE || length < -INT_MAX) {
            failure(server, "invalid_wait_result", EIO, -1);
            return -1;
        }
        if (length > 0) {
            uint64_t count = parse_read(server, (unsigned int)id, (size_t)length, measured);
            if (measured)
                server->count += count;
            else
                server->warmup_count += count;
            if (diagnostic)
                records[i] = count;
            if (server->streams[id].invalid)
                terminal[terminals++] = (unsigned int)id;
        } else if (terminal_read(server, (unsigned int)id, (int)-length, measured)) {
            terminal[terminals++] = (unsigned int)id;
        }
    }
    if (measured) {
        *post = clock_ns(CLOCK_MONOTONIC);
        if (*post < pre) {
            failure(server, "post_parse_clock", *post < 0 ? errno : EIO, -1);
            return -1;
        }
        observe_edges(server, pre, *post, prior);
        if (diagnostic)
            observe_diagnostic(server, pre, *post, results, records, n);
    }
    for (size_t i = 0; i < terminals; ++i) {
        if (!retire(server, terminal[i], measured ? server->drain_end : deadline))
            return -1;
    }
    return (int)n;
}

static bool warmup_barrier(struct server *server, int64_t deadline)
{
    uint64_t target = server->options.quota[0] * ACTIVE;
    while (before_deadline(deadline)) {
        bool complete = server->warmup_count == target;
        int n = dispatch(server, deadline, complete, NULL);
        if (n < 0 || server->errors)
            return false;
        if (complete && n == 0) {
            if (before_deadline(deadline))
                return true;
            break;
        }
    }
    failure(server, "warmup_deadline", errno, -1);
    return false;
}

static bool pong(struct server *server, int64_t deadline)
{
    int64_t now = clock_ns(CLOCK_MONOTONIC);
    if (now < 0) {
        failure(server, "pong_clock", errno, -1);
        return false;
    }
    char line[64];
    snprintf(line, sizeof(line), "PONG %" PRId64 "\n", now);
    return control_send(server, line, deadline);
}

static bool unsigned_argument(const char *argument, uint64_t max, uint64_t *number);

static bool arm_service(struct server *server, int64_t deadline)
{
    char line[CONTROL_LIMIT];
    uint64_t epoch;
    for (;;) {
        if (!control_line(server, line, deadline)) return false;
        if (strcmp(line, "PING") == 0) {
            if (!pong(server, deadline)) return false;
            ++server->pre_pings;
            continue;
        }
        if (server->pre_pings < CLOCK_REPLIES || strncmp(line, "ARM ", 4) != 0 ||
            !unsigned_argument(line + 4, INT64_MAX, &epoch)) {
            failure(server, "expected_arm_after_clock_witnesses", EPROTO, -1);
            return false;
        }
        break;
    }
    if (!warmup_barrier(server, deadline)) return false;
    int64_t now = clock_ns(CLOCK_MONOTONIC);
    int64_t span = server->options.measure_ns + server->options.drain_ns;
    if (now < 0 || (int64_t)epoch < now || (int64_t)epoch - now < 100 * NS_PER_MS ||
        (int64_t)epoch - now > 10 * NS_PER_S || (int64_t)epoch > INT64_MAX - span) {
        failure(server, "invalid_shared_epoch", EINVAL, -1);
        return false;
    }
    server->epoch = (int64_t)epoch;
    server->end = server->epoch + server->options.measure_ns;
    server->drain_end = server->end + server->options.drain_ns;
    snprintf(line, sizeof(line), "ARMED %" PRId64 "\n", server->epoch);
    if (!control_send(server, line, server->epoch < deadline ? server->epoch : deadline)) return false;
    server->armed = true;
    return true;
}

static bool sample_cpu(struct server *server)
{
    struct cpu_sample sample;
    sample.before = clock_ns(CLOCK_MONOTONIC);
    if (sample.before < 0)
        goto clock_failure;
    sample.value = clock_ns(CLOCK_THREAD_CPUTIME_ID);
    if (sample.value < 0)
        goto clock_failure;
    sample.after = clock_ns(CLOCK_MONOTONIC);
    if (sample.after < 0)
        goto clock_failure;
    if (sample.after < sample.before || sample.value < server->last_cpu_ns) {
        errno = EIO;
        goto clock_failure;
    }
    server->last_cpu_ns = sample.value;
    for (size_t i = 0; i < CPU_MARKS; ++i) {
        struct cpu_mark *mark = &server->cpu[i];
        if (sample.after < mark->ns) {
            mark->before = sample;
            mark->have_before = true;
        } else if (sample.before >= mark->ns && !mark->have_after) {
            mark->after = sample;
            mark->have_after = true;
        }
    }
    return true;

clock_failure:
    failure(server, "thread_cpu_bracket", errno, -1);
    return false;
}

static void scan_queue_depth(struct server *server, size_t edge)
{
    for (unsigned int id = 0; id < ACTIVE; ++id) {
        struct stream *stream = &server->streams[id];
        struct queue_readback *row = &server->queue_depth[edge][id];
        row->eof = stream->eof;
        row->parser_partial = stream->partial;
        row->before_ns = clock_ns(CLOCK_MONOTONIC);
        row->bytes = -1;
        if (stream->fd < 0) {
            row->error = ENOTCONN;
        } else if (ioctl(stream->fd, FIONREAD, &row->bytes) < 0) {
            row->error = errno;
            row->bytes = -1;
        }
        row->after_ns = clock_ns(CLOCK_MONOTONIC);
    }
    server->have_queue_scan[edge] = true;
}

static bool serve(struct server *server)
{
    for (int64_t offset = 0; offset < server->options.measure_ns; offset += NS_PER_S)
        server->edges[server->edge_count++].ns = server->epoch + offset;
    server->edges[server->edge_count++].ns = server->end;
    server->drain_edge.ns = server->drain_end;

    struct cpu_mark *cpu = server->cpu;
    cpu[START_CPU].ns = server->epoch;
    cpu[END_CPU].ns = server->end;
    cpu[DRAIN_CPU].ns = server->drain_end;
    int64_t checkpoints[2 * CPU_MARKS];
    size_t checkpoint_count = 0;
    for (size_t i = 0; i < CPU_MARKS; ++i) {
        int64_t approach = cpu[i].ns - CPU_MARGIN_MS * NS_PER_MS;
        // Close fixture boundaries can overlap. The preceding edge's sample
        // already provides a bracket on the near side of the later edge.
        if (i == 0 || approach > cpu[i - 1].ns)
            checkpoints[checkpoint_count++] = approach;
        checkpoints[checkpoint_count++] = cpu[i].ns;
    }

    size_t next = sample_cpu(server) ? 0 : checkpoint_count;
    int64_t now = 0;
    size_t queue_edge = 1;  // Start at the first complete measured second.
    do {
        int64_t deadline = next == checkpoint_count ? server->drain_end : checkpoints[next];
        if (server->options.diagnostic && queue_edge < server->edge_count &&
            server->edges[queue_edge].ns < deadline) deadline = server->edges[queue_edge].ns;
        if (dispatch(server, deadline, false, &now) < 0)
            return false;
        if (server->options.diagnostic && queue_edge < server->edge_count &&
            now >= server->edges[queue_edge].ns) {
            while (queue_edge + 1 < server->edge_count &&
                   now >= server->edges[queue_edge + 1].ns) ++queue_edge;
            scan_queue_depth(server, queue_edge++);
        }
        if (next < checkpoint_count && now >= checkpoints[next]) {
            do {
                ++next;
            } while (next < checkpoint_count && now >= checkpoints[next]);
            if (!sample_cpu(server))
                next = checkpoint_count;
        }
    } while (now < server->drain_end);
    server->service_complete = true;
    return true;
}

static void cleanup_data(struct server *server)
{
    enum phase previous = server->phase;
    server->phase = TEARDOWN;
    int64_t deadline = deadline_after(CONTROL_MS);
    for (unsigned int i = 0; i < STREAMS; ++i) {
        if (server->streams[i].registered && !retire(server, i, deadline))
            break;
    }
    // Destroying the set detaches any sockets that could not be removed.
    close_owned(server, &server->wait_fd, -1);
    for (unsigned int i = 0; i < STREAMS; ++i) {
        server->streams[i].registered = false;
        close_owned(server, &server->streams[i].fd, (int)i);
    }
    server->live = 0;
    close_owned(server, &server->control_listener, -1);
    close_owned(server, &server->data_listener, -1);
    server->phase = previous;
}

static void await_final(struct server *server)
{
    server->phase = POST_SERVICE;
    int64_t deadline = deadline_after(CONTROL_MS);
    if (deadline < 0) {
        failure(server, "post_service_clock", errno, -1);
        return;
    }
    if (!control_send(server, "FINISHED\n", deadline))
        return;
    cleanup_data(server);
    char line[CONTROL_LIMIT];
    while (control_line(server, line, deadline)) {
        if (strcmp(line, "PING") == 0) {
            if (!pong(server, deadline))
                return;
            ++server->post_pings;
        } else if (strcmp(line, "FINAL") == 0 && server->post_pings >= CLOCK_REPLIES) {
            server->final_requested = true;
            return;
        } else {
            failure(server, "expected_post_ping_or_final", EPROTO, -1);
            return;
        }
    }
}

struct report {
    char bytes[REPORT_CAPACITY];
    size_t length;
    bool failed;
};

static void append(struct report *report, const char *format, ...)
    __attribute__((format(printf, 2, 3)));

static void append(struct report *report, const char *format, ...)
{
    if (report->failed)
        return;
    va_list arguments;
    va_start(arguments, format);
    size_t available = sizeof(report->bytes) - report->length;
    int rc = vsnprintf(report->bytes + report->length, available, format, arguments);
    va_end(arguments);
    if (rc < 0 || (size_t)rc >= available) {
        report->failed = true;
        return;
    }
    report->length += (size_t)rc;
}

static const char *json_bool(bool value)
{
    return value ? "true" : "false";
}

static void write_bounds(struct report *report, struct bounds counts)
{
    append(report, "{\"lower\":%" PRIu64 ",\"upper\":%" PRIu64 "}", counts.lower, counts.upper);
}

static struct bounds interval_counts(struct bounds from, struct bounds to)
{
    return (struct bounds){to.lower > from.upper ? to.lower - from.upper : 0,
                           to.upper - from.lower};
}

static void write_validation(struct report *report, const struct server *server)
{
    append(report, "\"validated\":{\"total\":%" PRIu64 ",\"warmup_total\":%" PRIu64
           ",\"edges\":[", server->count, server->warmup_count);
    for (size_t i = 0; i < server->edge_count; ++i) {
        const struct edge *edge = &server->edges[i];
        append(report, "%s{\"guest_ns\":%" PRId64 ",\"offset_ns\":%" PRId64 ",\"cumulative\":",
               i ? "," : "", edge->ns, edge->ns - server->epoch);
        if (i < server->next_edge)
            write_bounds(report, edge->counts);
        else
            append(report, "null");
        append(report, "}");
    }
    append(report, "],\"in_window\":");
    bool have_end = server->edge_count && server->next_edge == server->edge_count;
    struct bounds end = {0};
    if (have_end) {
        end = server->edges[server->edge_count - 1].counts;
        write_bounds(report, interval_counts(server->edges[0].counts, end));
    } else {
        append(report, "null");
    }
    append(report, ",\"cumulative_at_drain_end\":");
    if (server->have_drain_edge)
        write_bounds(report, server->drain_edge.counts);
    else
        append(report, "null");
    append(report, ",\"in_drain\":");
    if (have_end && server->have_drain_edge) {
        struct bounds drain = interval_counts(end, server->drain_edge.counts);
        if (server->end == server->drain_end)
            drain = (struct bounds){0, 0};
        write_bounds(report, drain);
    } else {
        append(report, "null");
    }
    append(report, "},");
}

static void write_sample(struct report *report, const struct cpu_sample *sample, bool present)
{
    if (!present) {
        append(report, "null");
        return;
    }
    append(report, "{\"wall_before_ns\":%" PRId64 ",\"wall_after_ns\":%" PRId64
           ",\"cpu_ns\":%" PRId64 "}", sample->before, sample->after, sample->value);
}

static void write_cpu_interval(struct report *report, const struct cpu_mark *begin,
                               const struct cpu_mark *end)
{
    if (!begin->have_before || !end->have_after || end->after.value < begin->before.value) {
        append(report, "null");
        return;
    }
    uint64_t lower = 0;
    if (begin->have_after && end->have_before && end->before.value > begin->after.value)
        lower = (uint64_t)(end->before.value - begin->after.value);
    uint64_t upper = (uint64_t)(end->after.value - begin->before.value);
    if (begin->ns == end->ns)
        upper = 0;
    write_bounds(report, (struct bounds){lower, upper});
}

static void write_cpu(struct report *report, const struct server *server)
{
    const struct cpu_mark *cpu = server->cpu;
    append(report, "\"thread_cpu\":{\"in_window_ns\":");
    write_cpu_interval(report, &cpu[START_CPU], &cpu[END_CPU]);
    append(report, ",\"in_drain_ns\":");
    write_cpu_interval(report, &cpu[END_CPU], &cpu[DRAIN_CPU]);
    append(report, ",\"brackets\":[");
    for (size_t i = 0; i < CPU_MARKS; ++i) {
        append(report, "%s{\"guest_ns\":%" PRId64 ",\"before\":", i ? "," : "", cpu[i].ns);
        write_sample(report, &cpu[i].before, cpu[i].have_before);
        append(report, ",\"after\":");
        write_sample(report, &cpu[i].after, cpu[i].have_after);
        append(report, "}");
    }
    append(report, "]},");
}

static void write_reads(struct report *report, const struct read_stats *stats)
{
    append(report, "\"successful_reads\":%" PRIu64 ",\"bytes\":%" PRIu64
           ",\"records\":%" PRIu64, stats->reads, stats->bytes, stats->records);
}

static void write_occupancy(struct report *report, const struct occupancy *stats)
{
    append(report, "{\"distinct_data_socket_histogram\":[");
    for (size_t i = 0; i <= BATCH; ++i)
        append(report, "%s%" PRIu64, i ? "," : "", stats->cardinality[i]);
    append(report, "],\"positive_dispatches\":%" PRIu64 ",", stats->dispatches);
    write_reads(report, &stats->totals);
    append(report, "}");
}

static void ratio(struct report *report, uint64_t numerator, uint64_t denominator, double scale)
{
    if (denominator)
        append(report, "%.12g", (double)numerator * scale / (double)denominator);
    else
        append(report, "null");
}

static void write_diagnostic(struct report *report, const struct server *server)
{
    append(report, "\"diagnostic\":{\"enabled\":%s", json_bool(server->options.diagnostic));
    if (server->options.diagnostic) {
        append(report, ",\"receive_queue_scans\":[");
        for (size_t i = 1; i < server->edge_count; ++i) {
            append(report, "%s{\"edge_ns\":%" PRId64 ",\"observed\":%s,\"sockets\":[",
                   i == 1 ? "" : ",", server->edges[i].ns, json_bool(server->have_queue_scan[i]));
            if (server->have_queue_scan[i]) {
                for (unsigned int id = 0; id < ACTIVE; ++id) {
                    const struct queue_readback *r = &server->queue_depth[i][id];
                    append(report, "%s{\"id\":%u,\"before_ns\":%" PRId64
                           ",\"after_ns\":%" PRId64 ",\"queued_bytes\":%d,\"errno\":%d,"
                           "\"parser_partial_bytes\":%zu,\"eof\":%s}", id ? "," : "",
                           id, r->before_ns, r->after_ns, r->bytes, r->error,
                           r->parser_partial, json_bool(r->eof));
                }
            }
            append(report, "]}");
        }
        append(report, "]");
        const struct occupancy *buckets = server->occupancy;
        struct occupancy upper = buckets[INSIDE];
        for (size_t i = START_EDGE; i < DIAG_BUCKETS; ++i) {
            upper.dispatches += buckets[i].dispatches;
            upper.totals.reads += buckets[i].totals.reads;
            upper.totals.bytes += buckets[i].totals.bytes;
            upper.totals.records += buckets[i].totals.records;
            for (size_t j = 1; j <= BATCH; ++j)
                upper.cardinality[j] += buckets[i].cardinality[j];
        }
        append(report, ",\"inside\":");
        write_occupancy(report, &buckets[INSIDE]);
        append(report, ",\"including_ambiguous\":");
        write_occupancy(report, &upper);
        append(report, ",\"ambiguous_start\":");
        write_occupancy(report, &buckets[START_EDGE]);
        append(report, ",\"ambiguous_end\":");
        write_occupancy(report, &buckets[END_EDGE]);
        append(report, ",\"ambiguous_both\":");
        write_occupancy(report, &buckets[BOTH_EDGES]);
        const struct occupancy *inside = &buckets[INSIDE];
        append(report, ",\"inside_bytes_per_read\":");
        ratio(report, inside->totals.bytes, inside->totals.reads, 1.0);
        append(report, ",\"inside_records_per_read\":");
        ratio(report, inside->totals.records, inside->totals.reads, 1.0);
        append(report, ",\"inside_dispatches_per_million_records\":");
        ratio(report, inside->dispatches, inside->totals.records, 1000000.0);
    }
    append(report, "},");
}

static void write_stream(struct report *report, const struct server *server, unsigned int id)
{
    const struct stream *stream = &server->streams[id];
    const struct prefix *warm = &stream->prefix[0], *measured = &stream->prefix[1];
    uint64_t quota = id < ACTIVE ? server->options.quota[1] : 0;
    append(report, "%s{\"id\":%u,\"connected\":%s,\"count\":%" PRIu64 ",\"digest\":%" PRIu64
           ",\"warmup_count\":%" PRIu64 ",\"warmup_digest\":%" PRIu64 ",\"missing\":%" PRIu64
           ",\"eof\":%s,\"receive_errno\":%d,\"would_block\":%" PRIu64
           ",\"interrupted_reads\":%" PRIu64 ",\"partial_bytes\":%zu,\"partial_hex\":\"",
           id ? "," : "", id, json_bool(stream->connected), measured->count, measured->digest,
           warm->count, warm->digest, quota - measured->count, json_bool(stream->eof),
           stream->receive_errno, stream->would_block, stream->interrupted, stream->partial);
    for (size_t i = 0; i < stream->partial; ++i)
        append(report, "%02x", (unsigned int)stream->fragment[i]);
    append(report, "\",\"terminal_phase\":");
    if (stream->eof || stream->receive_errno || stream->invalid)
        append(report, "\"%s\"", phase_name[stream->terminal_phase]);
    else
        append(report, "null");
    append(report, ",\"invalid\":");
    if (stream->invalid) {
        append(report, "{\"reason\":\"%s\",\"word\":", stream->invalid);
        if (stream->bad_word < RECORD_SIZE / 8)
            append(report, "%u", stream->bad_word);
        else
            append(report, "null");
        append(report, ",\"expected\":%" PRIu64 ",\"observed\":%" PRIu64 "}",
               stream->expected, stream->observed);
    } else {
        append(report, "null");
    }
    if (server->options.diagnostic) {
        append(report, ",\"inside\":{");
        write_reads(report, &stream->inside);
        append(report, "},\"ambiguous\":{");
        write_reads(report, &stream->ambiguous);
        append(report, "}");
    }
    append(report, "}");
}

static bool render_report(struct report *report, const struct server *server)
{
    report->length = 0;
    report->failed = false;
    uint64_t target = server->options.quota[1] * ACTIVE;
    const char *status = server->errors ? "error" :
        server->count != target || server->eof != STREAMS ? "incomplete" : "ok";
    append(report, "{\"schema_version\":1,\"status\":\"%s\",\"mode\":\"%s\",\"seed\":%" PRIu64
           ",\"warmup_per_stream\":%" PRIu64 ",\"count_per_stream\":%" PRIu64
           ",\"intended_records\":%" PRIu64 ",\"missing_records\":%" PRIu64
           ",\"measure_ns\":%" PRId64 ",\"drain_ns\":%" PRId64 ",\"intended_records_per_s\":",
           status, server->options.native ? "native" : "direct", server->options.seed,
           server->options.quota[0], server->options.quota[1], target, target - server->count,
           server->options.measure_ns, server->options.drain_ns);
    ratio(report, target, (uint64_t)server->options.measure_ns, (double)NS_PER_S);
    append(report, ",\"epoch_ns\":%" PRId64 ",\"measure_end_ns\":%" PRId64
           ",\"drain_end_ns\":%" PRId64 ",\"clock_domain\":\"guest_monotonic\""
           ",\"cross_clock_edge_uncertainty_ns\":null,\"pre_pings\":%u,\"post_pings\":%u"
           ",\"warmed\":%s,\"armed\":%s,\"service_complete\":%s,\"final_requested\":%s"
           ",\"summary_sent\":%s,\"connected_streams\":%u,\"registered_streams\":%u"
           ",\"eof_streams\":%u,\"native_filters_stale_readiness\":%s,\"error_count\":%u,\"first_error\":",
           server->epoch, server->end, server->drain_end, server->pre_pings, server->post_pings,
           json_bool(server->warmed), json_bool(server->armed), json_bool(server->service_complete),
           json_bool(server->final_requested), json_bool(server->summary_sent), server->connected,
           server->registered, server->eof, json_bool(server->options.native), server->errors);
    if (server->first_error) {
        append(report, "{\"operation\":\"%s\",\"errno\":%d,\"stream\":%d,\"phase\":\"%s\"}",
               server->first_error, server->first_errno, server->first_error_stream,
               phase_name[server->first_error_phase]);
    } else {
        append(report, "null");
    }
    append(report, ",");
    write_validation(report, server);
    write_cpu(report, server);
    write_diagnostic(report, server);
    append(report, "\"streams\":[");
    for (unsigned int id = 0; id < STREAMS; ++id)
        write_stream(report, server, id);
    append(report, "]}\n");
    return !report->failed;
}

static bool save_report(int fd, const struct report *report)
{
    int64_t deadline = deadline_after(CONTROL_MS);
    // Attempt the local write even if the monotonic clock caused the trial to abort.
    size_t offset = 0;
    while (offset < report->length) {
        if (offset && deadline >= 0 && !before_deadline(deadline))
            return false;
        ssize_t n = write(fd, report->bytes + offset, report->length - offset);
        if (n > 0)
            offset += (size_t)n;
        else if (n == 0) {
            errno = EIO;
            return false;
        } else if (errno != EINTR || deadline < 0 || !before_deadline(deadline)) {
            return false;
        }
    }
    return true;
}

static void usage(FILE *file)
{
    fputs("Usage: telemetry_guest --bind IPv4 --port N --mode direct|native --seed U64\n"
          "       --warmup-per-stream W --count-per-stream C --output fresh_file --diagnostic 0|1\n"
          "       [--measure-ms 5000] [--drain-ms 4000]\n", file);
}

static bool unsigned_argument(const char *argument, uint64_t max, uint64_t *number)
{
    uint64_t result = 0;
    if (!*argument)
        return false;
    for (const char *p = argument; *p; ++p) {
        if (*p < '0' || *p > '9')
            return false;
        unsigned int digit = (unsigned int)(*p - '0');
        if (result > UINT64_MAX / 10 || (result == UINT64_MAX / 10 && digit > UINT64_MAX % 10))
            return false;
        result = result * 10 + digit;
    }
    if (result > max)
        return false;
    *number = result;
    return true;
}

static bool options_parse(struct options *options, int argc, char *argv[])
{
    enum { BIND, PORT, MODE, SEED, WARM, COUNT, OUTPUT, DIAG, MEASURE, DRAIN, ARGUMENTS };
    const char *const names[ARGUMENTS] = {
        "--bind", "--port", "--mode", "--seed", "--warmup-per-stream", "--count-per-stream",
        "--output", "--diagnostic", "--measure-ms", "--drain-ms"
    };
    const char *values[ARGUMENTS] = {0};
    for (int i = 1; i + 1 < argc; i += 2) {
        size_t arg = 0;
        while (arg < ARGUMENTS && strcmp(argv[i], names[arg]) != 0)
            ++arg;
        if (arg == ARGUMENTS || values[arg])
            return false;
        values[arg] = argv[i + 1];
    }
    if (argc % 2 == 0)
        return false;
    for (size_t i = 0; i <= DIAG; ++i) {
        if (!values[i])
            return false;
    }
    options->address.sin_family = AF_INET;
    if (inet_pton(AF_INET, values[BIND], &options->address.sin_addr) != 1)
        return false;
    uint64_t port, diagnostic, measure = MEASURE_MS, drain = DRAIN_MS;
    if (!unsigned_argument(values[PORT], UINT16_MAX - 1, &port) || port == 0 ||
        !unsigned_argument(values[SEED], UINT64_MAX, &options->seed) ||
        !unsigned_argument(values[WARM], UINT64_MAX / ACTIVE, &options->quota[0]) ||
        !unsigned_argument(values[COUNT], UINT64_MAX / ACTIVE, &options->quota[1]) ||
        !unsigned_argument(values[DIAG], 1, &diagnostic) ||
        (values[MEASURE] && !unsigned_argument(values[MEASURE], MEASURE_MS, &measure)) ||
        (values[DRAIN] && !unsigned_argument(values[DRAIN], DRAIN_MS, &drain)) ||
        !measure || !*values[OUTPUT])
        return false;
    if (strcmp(values[MODE], "native") == 0)
        options->native = true;
    else if (strcmp(values[MODE], "direct") != 0)
        return false;
    options->address.sin_port = htons((uint16_t)port);
    options->output = values[OUTPUT];
    options->diagnostic = diagnostic != 0;
    options->measure_ns = (int64_t)measure * NS_PER_MS;
    options->drain_ns = (int64_t)drain * NS_PER_MS;
    return true;
}

int main(int argc, char *argv[])
{
    if (argc == 2 && strcmp(argv[1], "--help") == 0) {
        usage(stdout);
        return 0;
    }
    static struct server server;
    static struct report report;
    if (!options_parse(&server.options, argc, argv)) {
        usage(stderr);
        return 2;
    }
    struct sigaction ignore_pipe = { .sa_handler = SIG_IGN };
    sigemptyset(&ignore_pipe.sa_mask);
    if (sigaction(SIGPIPE, &ignore_pipe, NULL) < 0) {
        perror("ignore SIGPIPE");
        return 1;
    }
    int output = open(server.options.output, O_WRONLY | O_CREAT | O_EXCL, 0644);
    if (output < 0) {
        perror("open fresh report");
        return 1;
    }
    server.control_listener = server.data_listener = server.control = server.wait_fd = -1;
    for (size_t i = 0; i < STREAMS; ++i) {
        server.streams[i].fd = -1;
        server.streams[i].bad_word = RECORD_SIZE / 8;
    }

    if (setup(&server)) {
        server.phase = WARMUP;
        int64_t deadline = deadline_after(SETUP_MS);
        if (deadline < 0) {
            failure(&server, "warmup_clock", errno, -1);
        } else if (warmup_barrier(&server, deadline) && control_send(&server, "WARMED\n", deadline)) {
            server.warmed = true;
            server.phase = PRE_ARM;
            deadline = deadline_after(CONTROL_MS);
            if (deadline < 0) {
                failure(&server, "pre_arm_clock", errno, -1);
            } else if (arm_service(&server, deadline)) {
                server.phase = SERVICE;
                if (serve(&server))
                    await_final(&server);
            }
        }
    }
    cleanup_data(&server);
    if (server.final_requested) {
        int64_t deadline = deadline_after(CONTROL_MS);
        server.summary_sent = true;
        if (deadline < 0) {
            failure(&server, "summary_clock", errno, -1);
            server.summary_sent = false;
        } else if (!render_report(&report, &server)) {
            failure(&server, "format_summary", EOVERFLOW, -1);
            server.summary_sent = false;
        } else if (!send_all(server.control, report.bytes, report.length, deadline)) {
            failure(&server, "send_summary", errno, -1);
            server.summary_sent = false;
        }
    }
    close_owned(&server, &server.control, -1);
    bool rendered = render_report(&report, &server);
    /* Junction's in-memory guest filesystem can outlive no host-side file.
       Retain the exact post-drain report on inherited stdout for the supervisor. */
    bool saved = rendered && save_report(output, &report);
    if (!saved)
        fprintf(stderr, "write local report: %s\n", report.failed ? "report buffer exhausted" : strerror(errno));
    if (close(output) < 0) {
        perror("close local report");
        saved = false;
    }
    bool forwarded = rendered && fputs("TELEMETRY_FINAL ", stdout) >= 0 &&
                     fwrite(report.bytes, 1, report.length, stdout) == report.length &&
                     fflush(stdout) == 0;
    if (rendered && !forwarded)
        perror("forward final report");
    if (server.first_error) {
        fprintf(stderr, "%s/%s (stream %d): %s\n", phase_name[server.first_error_phase],
                server.first_error, server.first_error_stream, strerror(server.first_errno));
    }
    return saved && forwarded && !server.errors ? 0 : 1;
}

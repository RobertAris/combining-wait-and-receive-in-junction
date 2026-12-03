#define _POSIX_C_SOURCE 200809L

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#define NO_ROW SIZE_MAX
#define SETUP_NS UINT64_C(5000000000)
#define DRAIN_NS UINT64_C(5000000000)
#define LEAD_NS UINT64_C(10000000)

enum {
    CONNS = 2,
    KEYS = 64,
    PAYLOAD_BYTES = 64,
    GET_BYTES = sizeof("get k00\r\n") - 1,
    VALUE_HEADER_BYTES = sizeof("VALUE k00 0 64\r\n") - 1,
    REPLY_BYTES = VALUE_HEADER_BYTES + PAYLOAD_BYTES + sizeof("\r\nEND\r\n") - 1,
    SEND_BUDGET = 16
};

static const char schedule_header[] = "ordinal\tcycle\tarm\tposition\tconn\toffset_ns\tkey";

struct request {
    uint64_t cycle, offset, release, written, completed;
    size_t next;
    unsigned conn, key;
    int position;
    char arm;
};

struct wire_key {
    char get[GET_BYTES + 1];
    char reply[REPLY_BYTES];
};

struct connection {
    int fd;
    size_t send_next, recv_next;
    size_t sent_bytes, recv_bytes;
    bool blocked;
    const char *failure;
};

static uint64_t now_ns(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) < 0)
        return 0;
    return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + (uint64_t)ts.tv_nsec;
}

static bool decimal(const char *field, uint64_t *out)
{
    uint64_t value = 0;
    if (!*field)
        return false;
    for (; *field; ++field) {
        if (*field < '0' || *field > '9')
            return false;
        unsigned digit = (unsigned)(*field - '0');
        if (value > (UINT64_MAX - digit) / 10)
            return false;
        value = value * 10 + digit;
    }
    *out = value;
    return true;
}

static bool parse_row(char *line, size_t ordinal, struct request *row)
{
    char *fields[7] = {line};
    for (size_t i = 1; i < 7; ++i) {
        char *tab = strchr(fields[i - 1], '\t');
        if (!tab)
            return false;
        *tab = '\0';
        fields[i] = tab + 1;
    }

    uint64_t number, conn, key;
    char arm = fields[2][0];
    const char *pos = fields[3];
    if (!decimal(fields[0], &number) || number != ordinal ||
        !decimal(fields[1], &row->cycle) ||
        (arm != 'A' && arm != 'B' && arm != 'C') || fields[2][1] != '\0' ||
        !decimal(fields[4], &conn) || conn >= CONNS ||
        !decimal(fields[5], &row->offset) ||
        !decimal(fields[6], &key) || key >= KEYS)
        return false;
    if (strcmp(pos, "-1") == 0)
        row->position = -1;
    else if (pos[0] >= '0' && pos[0] <= '8' && pos[1] == '\0')
        row->position = pos[0] - '0';
    else
        return false;

    row->arm = arm;
    row->conn = (unsigned)conn;
    row->key = (unsigned)key;
    row->next = NO_ROW;
    return true;
}

static bool strip_line_end(char *line, size_t len)
{
    if (memchr(line, '\0', len))
        return false;
    if (len && line[len - 1] == '\n') {
        --len;
        if (len && line[len - 1] == '\r')
            --len;
    }
    line[len] = '\0';
    return true;
}

static struct request *load_schedule(const char *path, size_t *count, size_t heads[CONNS])
{
    FILE *file = fopen(path, "r");
    if (!file) {
        perror(path);
        return NULL;
    }
    struct request *rows = NULL;
    size_t used = 0, capacity = 0;
    size_t tails[CONNS] = {NO_ROW, NO_ROW};
    char *line = NULL;
    size_t line_capacity = 0;
    const char *error = "invalid header";
    ssize_t length = getline(&line, &line_capacity, file);
    if (length < 0 || !strip_line_end(line, (size_t)length) ||
        strcmp(line, schedule_header) != 0)
        goto done;

    while ((length = getline(&line, &line_capacity, file)) >= 0) {
        struct request row = {0};
        error = "invalid row or decreasing offset";
        if (!strip_line_end(line, (size_t)length) || !parse_row(line, used, &row) ||
            (used && rows[used - 1].offset > row.offset))
            goto done;
        if (used == capacity) {
            error = "schedule allocation failed";
            if (capacity > SIZE_MAX / sizeof(*rows) / 2)
                goto done;
            size_t grown = capacity ? 2 * capacity : 256;
            struct request *new_rows = realloc(rows, grown * sizeof(*rows));
            if (!new_rows)
                goto done;
            rows = new_rows;
            capacity = grown;
        }
        size_t tail = tails[row.conn];
        if (tail == NO_ROW)
            heads[row.conn] = used;
        else
            rows[tail].next = used;
        tails[row.conn] = used;
        rows[used++] = row;
    }
    if (!feof(file) || ferror(file))
        error = "schedule read failed";
    else
        error = used ? NULL : "empty schedule";

done:
    if (error) {
        fprintf(stderr, "%s (after %zu schedule rows)\n", error, used);
        free(rows);
        rows = NULL;
    }
    free(line);
    fclose(file);
    *count = used;
    return rows;
}

static void build_wire_keys(struct wire_key wire[KEYS])
{
    for (unsigned i = 0; i < KEYS; ++i) {
        snprintf(wire[i].get, sizeof(wire[i].get), "get k%02u\r\n", i);
        snprintf(wire[i].reply, sizeof(wire[i].reply), "VALUE k%02u 0 64\r\n", i);
        memset(wire[i].reply + VALUE_HEADER_BYTES, 'A' + (int)(i % 26), PAYLOAD_BYTES);
        memcpy(wire[i].reply + VALUE_HEADER_BYTES + PAYLOAD_BYTES, "\r\nEND\r\n", 7);
    }
}

static bool setup_time_left(uint64_t deadline, uint64_t *remaining)
{
    uint64_t now = now_ns();
    if (!now || now >= deadline) {
        errno = now ? ETIMEDOUT : EIO;
        return false;
    }
    *remaining = deadline - now;
    return true;
}

static bool wait_socket(int fd, short events, uint64_t deadline)
{
    uint64_t remaining;
    while (setup_time_left(deadline, &remaining)) {
        struct pollfd pfd = {.fd = fd, .events = events};
        /* The entire setup window is five seconds. Round poll's wait up. */
        int ms = (int)((remaining + UINT64_C(999999)) / UINT64_C(1000000));
        int rc = poll(&pfd, 1, ms);
        if (rc > 0)
            return true;
        if (rc < 0 && errno != EINTR)
            return false;
    }
    return false;
}

static const char *open_connection(struct connection *conn, const struct sockaddr_in *peer,
                                   uint64_t deadline)
{
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0)
        return "setup_socket_error";
    conn->fd = fd;
    int flags = fcntl(fd, F_GETFL);
    int enable = 1;
    if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) < 0 ||
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &enable, sizeof(enable)) < 0)
        return "setup_socket_error";

    if (connect(fd, (const struct sockaddr *)peer, sizeof(*peer)) == 0)
        return NULL;
    if (errno != EINPROGRESS && errno != EINTR)
        return "setup_connect_error";
    if (!wait_socket(fd, POLLOUT, deadline))
        return errno == ETIMEDOUT ? "setup_timeout" : "setup_connect_error";

    int error;
    socklen_t len = sizeof(error);
    if (getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &len) < 0 || error)
        return "setup_connect_error";
    return NULL;
}

static const char *store_key(int fd, const struct wire_key *wire, unsigned key,
                             uint64_t deadline)
{
    char command[96];
    size_t length = (size_t)snprintf(command, sizeof(command), "set k%02u 0 0 64\r\n", key);
    memcpy(command + length, wire->reply + VALUE_HEADER_BYTES, PAYLOAD_BYTES + 2);
    length += PAYLOAD_BYTES + 2;
    uint64_t remaining;

    for (size_t sent = 0; sent < length;) {
        if (!setup_time_left(deadline, &remaining))
            return errno == ETIMEDOUT ? "setup_timeout" : "clock_error";
        ssize_t n = send(fd, command + sent, length - sent, 0);
        if (n > 0)
            sent += (size_t)n;
        else if (n < 0 && errno == EINTR)
            continue;
        else if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            if (!wait_socket(fd, POLLOUT, deadline))
                return errno == ETIMEDOUT ? "setup_timeout" : "setup_send_error";
        } else
            return "setup_send_error";
    }

    const char ack[] = "STORED\r\n";
    for (size_t received = 0; received < sizeof(ack) - 1;) {
        if (!setup_time_left(deadline, &remaining))
            return errno == ETIMEDOUT ? "setup_timeout" : "clock_error";
        char buf[32];
        ssize_t n = recv(fd, buf, sizeof(buf), 0);
        if (n > 0) {
            if ((size_t)n > sizeof(ack) - 1 - received ||
                memcmp(buf, ack + received, (size_t)n) != 0)
                return "setup_protocol_error";
            received += (size_t)n;
        } else if (n < 0 && errno == EINTR)
            continue;
        else if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            if (!wait_socket(fd, POLLIN, deadline))
                return errno == ETIMEDOUT ? "setup_timeout" : "setup_recv_error";
        } else
            return n == 0 ? "setup_peer_closed" : "setup_recv_error";
    }
    return NULL;
}

static const char *prepare_cache(struct connection conns[CONNS], const struct sockaddr_in *peer,
                                 const struct wire_key wire[KEYS])
{
    uint64_t now = now_ns();
    if (!now)
        return "clock_error";
    uint64_t deadline = now + SETUP_NS;
    for (size_t i = 0; i < CONNS; ++i) {
        const char *failure = open_connection(&conns[i], peer, deadline);
        if (failure)
            return failure;
    }
    for (unsigned i = 0; i < KEYS; ++i) {
        const char *failure = store_key(conns[0].fd, &wire[i], i, deadline);
        if (failure)
            return failure;
    }
    return NULL;
}

static void fail_connection(struct connection *conn, const char *reason)
{
    conn->failure = reason;
    close(conn->fd);
    conn->fd = -1;
}

static bool active(const struct connection *conn)
{
    return conn->fd >= 0 && conn->recv_next != NO_ROW;
}

static struct connection *next_sender(struct connection conns[CONNS], const struct request *rows,
                                      uint64_t elapsed)
{
    struct connection *first = NULL;
    for (size_t i = 0; i < CONNS; ++i) {
        struct connection *conn = &conns[i];
        size_t next = conn->send_next;
        if (conn->fd >= 0 && next != NO_ROW && !conn->blocked &&
            rows[next].offset <= elapsed && (!first || next < first->send_next))
            first = conn;
    }
    return first;
}

static const char *send_due(struct connection conns[CONNS], struct request *rows,
                            const struct wire_key wire[KEYS], uint64_t t0, uint64_t deadline)
{
    /* Bound each send batch so overdue traffic cannot starve either receiver. */
    for (unsigned i = 0; i < SEND_BUDGET; ++i) {
        uint64_t now = now_ns();
        if (!now)
            return "clock_error";
        if (now >= deadline)
            return "timeout";
        if (now < t0)
            break;

        struct connection *conn = next_sender(conns, rows, now - t0);
        if (!conn)
            break;
        struct request *row = &rows[conn->send_next];
        const char *data = wire[row->key].get + conn->sent_bytes;
        size_t remaining = GET_BYTES - conn->sent_bytes;
        if (!row->release) {
            uint64_t release = now_ns();
            if (!release)
                return "clock_error";
            if (release >= deadline)
                return "timeout";
            row->release = release;
        }

        ssize_t n = send(conn->fd, data, remaining, 0);
        if (n == (ssize_t)remaining) {
            row->written = now_ns();
            if (!row->written)
                return "clock_error";
            conn->send_next = row->next;
            conn->sent_bytes = 0;
        } else if (n > 0) {
            conn->sent_bytes += (size_t)n;
        } else if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            conn->blocked = true;
        } else if (n == 0 || errno != EINTR) {
            fail_connection(conn, "send_error");
        }
    }
    return NULL;
}

static const char *receive_ready(struct connection *conn, struct request *rows,
                                 const struct wire_key wire[KEYS], short events,
                                 uint64_t deadline)
{
    char buf[2048];
    ssize_t n = recv(conn->fd, buf, sizeof(buf), 0);
    if (n == 0) {
        fail_connection(conn, "peer_closed");
        return NULL;
    }
    if (n < 0) {
        if (errno == EINTR)
            return NULL;
        if ((errno != EAGAIN && errno != EWOULDBLOCK) || (events & (POLLERR | POLLHUP)))
            fail_connection(conn, "recv_error");
        return NULL;
    }

    /* Compare each fragment against the outstanding FIFO head's exact frame. */
    for (size_t offset = 0; offset < (size_t)n;) {
        if (conn->recv_next == conn->send_next) {
            fail_connection(conn, "unexpected_response");
            break;
        }
        struct request *row = &rows[conn->recv_next];
        size_t take = REPLY_BYTES - conn->recv_bytes;
        if (take > (size_t)n - offset)
            take = (size_t)n - offset;
        if (memcmp(buf + offset, wire[row->key].reply + conn->recv_bytes, take) != 0) {
            fail_connection(conn, "protocol_error");
            break;
        }
        offset += take;
        conn->recv_bytes += take;
        if (conn->recv_bytes == REPLY_BYTES) {
            uint64_t completion = now_ns();
            if (!completion)
                return "clock_error";
            if (completion >= deadline)
                return "timeout";
            row->completed = completion;
            conn->recv_bytes = 0;
            conn->recv_next = row->next;
        }
    }
    return NULL;
}

static const char *run_schedule(struct connection conns[CONNS], struct request *rows, size_t count,
                                const struct wire_key wire[KEYS], uint64_t t0)
{
    uint64_t deadline = t0 + rows[count - 1].offset + DRAIN_NS;
    while (active(&conns[0]) || active(&conns[1])) {
        const char *failure = send_due(conns, rows, wire, t0, deadline);
        if (failure)
            return failure;

        struct pollfd fds[CONNS];
        for (size_t i = 0; i < CONNS; ++i) {
            fds[i].fd = active(&conns[i]) ? conns[i].fd : -1;
            fds[i].events = POLLIN | (conns[i].blocked ? POLLOUT : 0);
            fds[i].revents = 0;
        }
        int ready = poll(fds, CONNS, 0);
        if (ready < 0 && errno != EINTR)
            return "poll_error";
        if (ready <= 0)
            continue;

        for (size_t i = 0; i < CONNS; ++i) {
            short events = fds[i].revents;
            if (events & POLLNVAL) {
                fail_connection(&conns[i], "poll_error");
                continue;
            }
            if (events & POLLOUT)
                conns[i].blocked = false;
            if (events & (POLLIN | POLLERR | POLLHUP)) {
                failure = receive_ready(&conns[i], rows, wire, events, deadline);
                if (failure)
                    return failure;
            }
        }
    }
    return NULL;
}

static bool write_results(FILE *out, const struct request *rows, size_t count, uint64_t t0,
                          const struct connection conns[CONNS], const char *failure)
{
    bool success = !failure && !conns[0].failure && !conns[1].failure;
    fputs("ordinal,cycle,arm,position,conn,offset_ns,key,intended_ns,release_ns,write_ns,"
          "completion_ns,status\n", out);
    for (size_t i = 0; i < count; ++i) {
        const struct request *row = &rows[i];
        const char *status = "ok";
        if (!row->completed) {
            const char *connection_failure = conns[row->conn].failure;
            status = connection_failure ? connection_failure : (failure ? failure : "incomplete");
            success = false;
        }
        fprintf(out, "%zu,%" PRIu64 ",%c,%d,%u,%" PRIu64 ",%u,%" PRIu64 ",%" PRIu64
                ",%" PRIu64 ",%" PRIu64 ",%s\n",
                i, row->cycle, row->arm, row->position, row->conn, row->offset, row->key,
                t0 ? t0 + row->offset : 0, row->release, row->written, row->completed, status);
    }
    bool write_error = ferror(out);
    if (fclose(out) == EOF || write_error) {
        fprintf(stderr, "could not write output CSV\n");
        return false;
    }
    return success;
}

int main(int argc, char **argv)
{
    uint64_t port;
    struct sockaddr_in peer = {.sin_family = AF_INET};
    if (argc != 5 || inet_pton(AF_INET, argv[1], &peer.sin_addr) != 1 ||
        !decimal(argv[2], &port) || !port || port > UINT16_MAX) {
        fprintf(stderr, "usage: mc_probe IPV4 PORT SCHEDULE.tsv OUT.csv\n");
        return EXIT_FAILURE;
    }
    peer.sin_port = htons((uint16_t)port);

    size_t count, heads[CONNS] = {NO_ROW, NO_ROW};
    struct request *rows = load_schedule(argv[3], &count, heads);
    if (!rows)
        return EXIT_FAILURE;
    uint64_t now = now_ns();
    if (!now || now > UINT64_MAX - SETUP_NS - LEAD_NS - DRAIN_NS ||
        rows[count - 1].offset > UINT64_MAX - now - SETUP_NS - LEAD_NS - DRAIN_NS) {
        fprintf(stderr, "cannot represent schedule on CLOCK_MONOTONIC\n");
        free(rows);
        return EXIT_FAILURE;
    }

    FILE *out = fopen(argv[4], "wx");
    if (!out) {
        perror(argv[4]);
        free(rows);
        return EXIT_FAILURE;
    }

    struct wire_key wire[KEYS];
    build_wire_keys(wire);
    struct connection conns[CONNS];
    for (size_t i = 0; i < CONNS; ++i) {
        conns[i] = (struct connection){
            .fd = -1, .send_next = heads[i], .recv_next = heads[i]
        };
    }
    struct sigaction ignore = {.sa_handler = SIG_IGN};
    const char *failure = "setup_signal_error";
    if (sigemptyset(&ignore.sa_mask) == 0 && sigaction(SIGPIPE, &ignore, NULL) == 0)
        failure = prepare_cache(conns, &peer, wire);

    uint64_t t0 = 0;
    if (!failure) {
        now = now_ns();
        if (!now)
            failure = "clock_error";
        else if (now > UINT64_MAX - LEAD_NS - DRAIN_NS ||
                 rows[count - 1].offset > UINT64_MAX - now - LEAD_NS - DRAIN_NS)
            failure = "schedule_overflow";
        else {
            uint64_t requested;
            const char *origin = getenv("MC_COMMON_EPOCH_NS");
            if (!origin || !decimal(origin, &requested) || requested <= now ||
                requested - now > UINT64_C(5000000000) ||
                requested > UINT64_MAX - DRAIN_NS - rows[count-1].offset) {
                failure = "common_epoch_missed_or_invalid";
            } else {
                t0 = requested;
                failure = run_schedule(conns, rows, count, wire, t0);
            }
        }
    }

    for (size_t i = 0; i < CONNS; ++i) {
        if (conns[i].fd >= 0)
            close(conns[i].fd);
        if (conns[i].failure)
            fprintf(stderr, "connection %zu: %s\n", i, conns[i].failure);
    }
    if (failure)
        fprintf(stderr, "%s\n", failure);

    bool success = write_results(out, rows, count, t0, conns, failure);
    free(rows);
    return success ? EXIT_SUCCESS : EXIT_FAILURE;
}

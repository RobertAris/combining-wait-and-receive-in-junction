#if defined(__linux__)
#define _POSIX_C_SOURCE 200809L
#else
#define _DARWIN_C_SOURCE
#endif

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#ifdef __linux__
#include <sys/epoll.h>
#endif

#define NS_PER_MS UINT64_C(1000000)
#define SETUP_NS (60 * 1000 * NS_PER_MS)
#define DRAIN_NS (2 * 1000 * NS_PER_MS)
#define NONE UINT32_MAX

enum {
    KEY_COUNT = 4096, DEPTH = 4, RELEASE_BATCH = 32, EVENT_BATCH = 32, READ_BATCH = 8,
    GET_LEN = sizeof("get k0000000000000000000\r\n") - 1,
    SET_LEN = sizeof("set k0000000000000000000 0 0 2\r\n00\r\n") - 1,
    VALUE_LEN = sizeof("VALUE k0000000000000000000 0 2\r\n00\r\nEND\r\n") - 1,
    STORED_LEN = sizeof("STORED\r\n") - 1,
    PLAN_HEADER = 32, PLAN_ROW = 24, RESULT_HEADER = 16, RESULT_ROW = 32,
    VALIDATED = 0, TIMEOUT = 1, ERROR = 2
};

struct Wire {
    char get[GET_LEN + 1], set[SET_LEN + 1], value[VALUE_LEN + 1];
};
static struct Wire wire[KEY_COUNT];

struct Arrival {
    uint64_t due;
    uint32_t ordinal, index;
};

struct Request {
    uint32_t next;
    uint16_t connection, key;
    uint8_t operation;
};

struct Result {
    uint64_t attempted, written, received;
};

struct Conn {
    int fd;
    uint32_t pending, tail, remaining;
    uint32_t inflight[DEPTH];
    unsigned head, count;
    size_t sent, matched;
    bool write_blocked, failed;
};

struct Client {
    struct Arrival *arrivals;
    struct Request *requests;
    struct Result *results;
    struct Conn *conns;
    uint32_t shard, shards, nconns, nrows, remaining;
    uint64_t end_offset, start, end, deadline;
    const char *first_fault;
    uint32_t fault_conn;
    bool wait_failed;
#ifdef __linux__
    int epoll_fd;
#else
    struct pollfd *pollfds;
    uint32_t poll_next;
#endif
};

static uint64_t now_ns(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) < 0) {
        perror("CLOCK_MONOTONIC");
        exit(EXIT_FAILURE);
    }
    return (uint64_t)ts.tv_sec * 1000 * NS_PER_MS + (uint64_t)ts.tv_nsec;
}

static uint64_t get_le(const unsigned char *bytes, size_t length)
{
    uint64_t value = 0;
    for (size_t i = 0; i < length; ++i)
        value |= (uint64_t)bytes[i] << (8 * i);
    return value;
}

static void put_le(unsigned char *bytes, uint64_t value)
{
    for (size_t i = 0; i < 8; ++i) {
        bytes[i] = (unsigned char)value;
        value >>= 8;
    }
}

static bool decimal(const char *s, size_t length, uint64_t *out)
{
    uint64_t value = 0;
    if (length == 0)
        return false;
    for (size_t i = 0; i < length; ++i) {
        if (s[i] < '0' || s[i] > '9')
            return false;
        unsigned digit = (unsigned)(s[i] - '0');
        if (value > (UINT64_MAX - digit) / 10)
            return false;
        value = value * 10 + digit;
    }
    *out = value;
    return true;
}

static int compare_ordinal(const void *left, const void *right)
{
    const struct Arrival *a = left, *b = right;
    return (a->ordinal > b->ordinal) - (a->ordinal < b->ordinal);
}

static int compare_arrival(const void *left, const void *right)
{
    const struct Arrival *a = left, *b = right;
    if (a->due != b->due)
        return a->due < b->due ? -1 : 1;
    return compare_ordinal(left, right);
}

static bool read_plan(struct Client *c, FILE *plan, off_t size)
{
    unsigned char header[PLAN_HEADER], row[PLAN_ROW];
    if (fread(header, 1, sizeof(header), plan) != sizeof(header) ||
        memcmp(header, "MCUSR1\0", 8) != 0)
        return false;
    c->shard = (uint32_t)get_le(header + 8, 4);
    c->shards = (uint32_t)get_le(header + 12, 4);
    uint32_t total = (uint32_t)get_le(header + 16, 4);
    c->remaining = c->nrows = (uint32_t)get_le(header + 20, 4);
    c->end_offset = get_le(header + 24, 8);
    if (c->shard >= c->shards || total == 0 || total > UINT16_MAX + 1u ||
        c->end_offset == 0 || c->end_offset > UINT64_MAX - DRAIN_NS ||
        (uint64_t)size != PLAN_HEADER + (uint64_t)c->nrows * PLAN_ROW)
        return false;
    if (c->shard < total)
        c->nconns = 1 + (total - 1 - c->shard) / c->shards;

    size_t rows = c->nrows ? c->nrows : 1;
    if (rows > SIZE_MAX / sizeof(*c->results))
        return false;
    c->arrivals = calloc(rows, sizeof(*c->arrivals));
    c->requests = calloc(rows, sizeof(*c->requests));
    c->results = malloc(rows * sizeof(*c->results));
    if (!c->arrivals || !c->requests || !c->results) {
        perror("allocate plan");
        return false;
    }
    c->conns = calloc(c->nconns ? c->nconns : 1, sizeof(*c->conns));
    if (!c->conns) {
        perror("allocate connections");
        return false;
    }
    for (uint32_t i = 0; i < c->nconns; ++i) {
        c->conns[i].fd = -1;
        c->conns[i].pending = NONE;
    }
    bool ordered_ordinals = true, ordered_arrivals = true;
    for (uint32_t i = 0; i < c->nrows; ++i) {
        if (fread(row, 1, sizeof(row), plan) != sizeof(row))
            return false;
        uint64_t due = get_le(row, 8);
        uint32_t ordinal = (uint32_t)get_le(row + 8, 4);
        uint32_t connection = (uint32_t)get_le(row + 12, 2);
        uint16_t key = (uint16_t)get_le(row + 14, 2);
        uint8_t op = row[16];
        if (due >= c->end_offset || connection >= total ||
            connection % c->shards != c->shard || key >= KEY_COUNT || op > 1)
            return false;
        uint16_t slot = (uint16_t)(connection / c->shards);
        c->conns[slot].remaining++;
        c->arrivals[i] = (struct Arrival){due, ordinal, i};
        c->requests[i] = (struct Request){NONE, slot, key, op};
        c->results[i] = (struct Result){0};
        if (i) {
            ordered_ordinals &= c->arrivals[i - 1].ordinal < ordinal;
            ordered_arrivals &= compare_arrival(&c->arrivals[i - 1], &c->arrivals[i]) <= 0;
        }
    }
    if (fgetc(plan) != EOF || ferror(plan))
        return false;
    if (!ordered_ordinals) {
        qsort(c->arrivals, c->nrows, sizeof(*c->arrivals), compare_ordinal);
        for (uint32_t i = 1; i < c->nrows; ++i)
            if (c->arrivals[i - 1].ordinal == c->arrivals[i].ordinal)
                return false;
    }
    if (!ordered_ordinals || !ordered_arrivals)
        qsort(c->arrivals, c->nrows, sizeof(*c->arrivals), compare_arrival);
    return true;
}

static bool load_plan(struct Client *c, const char *path)
{
    int fd = open(path, O_RDONLY | O_NONBLOCK);
    if (fd < 0) {
        perror(path);
        return false;
    }
    struct stat st;
    FILE *plan = NULL;
    if (fstat(fd, &st) == 0 && S_ISREG(st.st_mode))
        plan = fdopen(fd, "rb");
    if (!plan) {
        close(fd);
        fprintf(stderr, "%s: cannot open regular plan\n", path);
        return false;
    }
    bool ok = read_plan(c, plan, st.st_size);
    if (fclose(plan) != 0 || !ok) {
        fprintf(stderr, "%s: invalid or unreadable plan\n", path);
        return false;
    }
    return true;
}

static void init_wire(void)
{
    for (unsigned k = 0; k < KEY_COUNT; ++k) {
        struct Wire *w = &wire[k];
        snprintf(w->get, sizeof(w->get), "get k%019u\r\n", k);
        snprintf(w->set, sizeof(w->set), "set k%019u 0 0 2\r\n%02x\r\n", k, k % 256);
        snprintf(w->value, sizeof(w->value), "VALUE k%019u 0 2\r\n%02x\r\nEND\r\n", k, k % 256);
    }
}

static int connect_one(const struct sockaddr_in *address, uint64_t deadline)
{
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0)
        return -1;
    int one = 1;
    if (fcntl(fd, F_SETFL, O_NONBLOCK) < 0 ||
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one)) < 0)
        goto fail;
    if (connect(fd, (const struct sockaddr *)address, sizeof(*address)) == 0)
        return fd;
    if (errno != EINPROGRESS && errno != EINTR)
        goto fail;
    struct pollfd p = {fd, POLLOUT, 0};
    for (;;) {
        uint64_t now = now_ns();
        if (now >= deadline) {
            errno = ETIMEDOUT;
            goto fail;
        }
        int ms = (int)((deadline - now + NS_PER_MS - 1) / NS_PER_MS);
        int ready = poll(&p, 1, ms);
        if (ready == 0 || (ready < 0 && errno == EINTR))
            continue;
        if (ready < 0)
            goto fail;
        int error = 0;
        socklen_t length = sizeof(error);
        if (getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &length) < 0)
            goto fail;
        if (error == 0 && (p.revents & POLLOUT) && !(p.revents & (POLLERR | POLLHUP)))
            return fd;
        errno = error ? error : ECONNRESET;
        goto fail;
    }
fail: {
        int error = errno;
        close(fd);
        errno = error;
        return -1;
    }
}

static bool watch(struct Client *c, uint32_t slot, bool add, bool write)
{
    struct Conn *s = &c->conns[slot];
#ifdef __linux__
    struct epoll_event ev = {.events = EPOLLIN | (write ? EPOLLOUT : 0), .data.u32 = slot};
    if (epoll_ctl(c->epoll_fd, add ? EPOLL_CTL_ADD : EPOLL_CTL_MOD, s->fd, &ev) < 0)
        return false;
#else
    (void)add;
    c->pollfds[slot] = (struct pollfd){s->fd, POLLIN | (write ? POLLOUT : 0), 0};
#endif
    s->write_blocked = write;
    return true;
}

static void close_conn(struct Client *c, uint32_t slot)
{
    struct Conn *s = &c->conns[slot];
#ifdef __linux__
    epoll_ctl(c->epoll_fd, EPOLL_CTL_DEL, s->fd, NULL);
#else
    c->pollfds[slot].fd = -1;
#endif
    close(s->fd);
    s->fd = -1;
}

static bool connect_shard(struct Client *c, const struct sockaddr_in *address)
{
#ifdef __linux__
    c->epoll_fd = epoll_create1(EPOLL_CLOEXEC);
    if (c->epoll_fd < 0) {
        perror("epoll_create1");
        return false;
    }
#else
    c->pollfds = calloc(c->nconns ? c->nconns : 1, sizeof(*c->pollfds));
    if (!c->pollfds) {
        perror("allocate poll descriptors");
        return false;
    }
#endif
    uint64_t deadline = now_ns() + SETUP_NS;
    for (uint32_t i = 0; i < c->nconns; ++i) {
        if (now_ns() >= deadline) {
            fprintf(stderr, "shard connect deadline expired\n");
            return false;
        }
        c->conns[i].fd = connect_one(address, deadline);
        if (c->conns[i].fd < 0 || !watch(c, i, true, false)) {
            fprintf(stderr, "connection %u setup: %s\n", c->shard + i * c->shards, strerror(errno));
            return false;
        }
    }
    return true;
}

static void fail_conn(struct Client *c, uint32_t slot, const char *reason)
{
    struct Conn *s = &c->conns[slot];
    if (!c->first_fault) {
        c->first_fault = reason;
        c->fault_conn = c->shard + slot * c->shards;
    }
    s->failed = true;
    c->remaining -= s->remaining;
    close_conn(c, slot);
}

static void flush_conn(struct Client *c, uint32_t slot)
{
    struct Conn *s = &c->conns[slot];
    bool blocked = false;
    while (s->pending != NONE && s->count < DEPTH) {
        uint32_t index = s->pending;
        const struct Request *r = &c->requests[index];
        const struct Wire *w = &wire[r->key];
        struct Result *out = &c->results[index];
        const char *command = r->operation ? w->set : w->get;
        size_t length = r->operation ? SET_LEN : GET_LEN;
        uint64_t stamp = now_ns();
        if (stamp >= c->deadline)
            return;
        if (!out->attempted)
            out->attempted = stamp;
        ssize_t n = send(s->fd, command + s->sent, length - s->sent, 0);
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR)) {
            blocked = true;
            break;
        }
        if (n <= 0) {
            fail_conn(c, slot, "send failed");
            return;
        }
        s->sent += (size_t)n;
        if (s->sent < length) {
            blocked = true;
            break;
        }
        out->written = now_ns();
        s->sent = 0;
        s->pending = r->next;
        s->inflight[(s->head + s->count) % DEPTH] = index;
        s->count++;
    }
    if (blocked != s->write_blocked && !watch(c, slot, false, blocked))
        fail_conn(c, slot, "cannot update write readiness");
}

/* All complete frames ending in the same recv share its observation time. */
static bool consume(struct Client *c, struct Conn *s, const char *data, size_t length,
                    uint64_t stamp)
{
    while (length) {
        if (s->count == 0)
            return false;
        uint32_t index = s->inflight[s->head];
        const struct Request *r = &c->requests[index];
        const char *expected = r->operation ? "STORED\r\n" : wire[r->key].value;
        size_t total = r->operation ? STORED_LEN : VALUE_LEN;
        size_t part = total - s->matched;
        if (part > length)
            part = length;
        if (memcmp(data, expected + s->matched, part) != 0)
            return false;
        data += part;
        length -= part;
        s->matched += part;
        if (s->matched == total) {
            c->results[index].received = stamp;
            s->matched = 0;
            s->head = (s->head + 1) % DEPTH;
            s->count--;
            s->remaining--;
            c->remaining--;
        }
    }
    return true;
}

static void receive(struct Client *c, uint32_t slot, bool error, bool hangup)
{
    struct Conn *s = &c->conns[slot];
    char buffer[DEPTH * VALUE_LEN + 1];
    for (unsigned i = 0; i < READ_BATCH; ++i) {
        ssize_t n = recv(s->fd, buffer, sizeof(buffer), 0);
        if (n > 0) {
            uint64_t stamp = now_ns();
            if (stamp >= c->deadline)
                return;
            if (!consume(c, s, buffer, (size_t)n, stamp)) {
                fail_conn(c, slot, "unexpected response bytes");
                return;
            }
        } else if (n == 0) {
            if (s->remaining || error)
                fail_conn(c, slot, "peer closed before completing its stream");
            else
                close_conn(c, slot);
            return;
        } else if (errno == EINTR) {
            continue;
        } else {
            if (error || hangup || (errno != EAGAIN && errno != EWOULDBLOCK))
                fail_conn(c, slot, "receive failed");
            return;
        }
    }
}

static void service(struct Client *c, uint32_t slot, bool read, bool write,
                    bool error, bool hangup)
{
    struct Conn *s = &c->conns[slot];
    if (read || error || hangup)
        receive(c, slot, error, hangup);
    if (!error && !hangup && s->fd >= 0 && s->pending != NONE && s->count < DEPTH &&
        (write || !s->write_blocked))
        flush_conn(c, slot);
}

static bool wait_events(struct Client *c, int millis)
{
    /* Return to the arrival schedule between bounded readiness batches. */
#ifdef __linux__
    struct epoll_event events[EVENT_BATCH];
    int n = epoll_wait(c->epoll_fd, events, EVENT_BATCH, millis);
    for (int i = 0; i < n; ++i) {
        uint32_t bits = events[i].events;
        service(c, events[i].data.u32, bits & EPOLLIN, bits & EPOLLOUT,
                bits & EPOLLERR, bits & EPOLLHUP);
    }
#else
    int n = poll(c->pollfds, c->nconns, millis);
    int budget = n < EVENT_BATCH ? n : EVENT_BATCH;
    /* poll is level-triggered. Resume after the last serviced descriptor. */
    for (uint32_t scanned = 0; budget > 0 && scanned < c->nconns; ++scanned) {
        uint32_t i = c->poll_next;
        if (++c->poll_next == c->nconns)
            c->poll_next = 0;
        short bits = c->pollfds[i].revents;
        if (!bits)
            continue;
        --budget;
        service(c, i, bits & POLLIN, bits & POLLOUT,
                bits & (POLLERR | POLLNVAL), bits & POLLHUP);
    }
#endif
    return n >= 0 || errno == EINTR;
}

static bool publish_ready(const char *path)
{
    const char suffix[] = ".XXXXXX";
    size_t length = strlen(path);
    char *temporary = malloc(length + sizeof(suffix));
    if (!temporary)
        return false;
    memcpy(temporary, path, length);
    memcpy(temporary + length, suffix, sizeof(suffix));
    int fd = mkstemp(temporary);
    bool ok = false;
    if (fd >= 0) {
        char pid[32];
        int len = snprintf(pid, sizeof(pid), "%ld\n", (long)getpid());
        ok = true;
        for (size_t used = 0; used < (size_t)len;) {
            ssize_t n = write(fd, pid + used, (size_t)len - used);
            if (n < 0 && errno == EINTR)
                continue;
            if (n <= 0) {
                if (n == 0)
                    errno = EIO;
                ok = false;
                break;
            }
            used += (size_t)n;
        }
        int error = errno;
        if (close(fd) < 0 && ok) {
            ok = false;
            error = errno;
        }
        if (ok) {
            ok = link(temporary, path) == 0;
            error = errno;
        }
        unlink(temporary);
        errno = error;
    }
    free(temporary);
    return ok;
}

static bool read_start(int fd, uint64_t *start)
{
    char text[22]; /* 20 digits, newline, and a byte to detect trailing data. */
    struct stat st;
    if (fstat(fd, &st) < 0 || !S_ISREG(st.st_mode) || st.st_size < 2 ||
        st.st_size >= (off_t)sizeof(text))
        return false;
    size_t used = 0;
    while (used < sizeof(text)) {
        ssize_t n = read(fd, text + used, sizeof(text) - used);
        if (n == 0)
            break;
        if (n < 0 && errno == EINTR)
            continue;
        if (n < 0)
            return false;
        used += (size_t)n;
    }
    return used == (size_t)st.st_size && text[used - 1] == '\n' &&
        decimal(text, used - 1, start);
}

static bool await_start(struct Client *c, const char *path)
{
    uint64_t limit = now_ns() + SETUP_NS;
    c->deadline = limit;
    while (now_ns() < limit) {
        int fd = open(path, O_RDONLY | O_NONBLOCK);
        if (fd >= 0) {
            bool ok = read_start(fd, &c->start);
            close(fd);
            uint64_t now = now_ns();
            if (!ok || c->start <= now || c->start - now > SETUP_NS ||
                c->start > UINT64_MAX - c->end_offset - DRAIN_NS) {
                fprintf(stderr, "%s: invalid monotonic start or start outside launch window\n", path);
                return false;
            }
            c->end = c->start + c->end_offset;
            c->deadline = c->end + DRAIN_NS;
            return true;
        }
        if (errno != ENOENT && errno != EINTR) {
            perror(path);
            return false;
        }
        if (!wait_events(c, 5)) {
            perror("wait for START_FILE");
            return false;
        }
    }
    fprintf(stderr, "%s: start file deadline expired\n", path);
    return false;
}

static void release(struct Client *c, uint32_t index)
{
    struct Request *r = &c->requests[index];
    struct Conn *s = &c->conns[r->connection];
    if (s->fd < 0)
        return;
    if (s->pending == NONE)
        s->pending = index;
    else
        c->requests[s->tail].next = index;
    s->tail = index;
    if (!s->write_blocked && s->count < DEPTH)
        flush_conn(c, r->connection);
}

static void run(struct Client *c)
{
    uint32_t cursor = 0;
    for (;;) {
        uint64_t now = now_ns();
        if (now >= c->deadline || (now >= c->end && !c->remaining))
            return;

        /* Avoid timer wakeup latency while admitting measured arrivals. */
        uint64_t wait_ns = 0;
        if (now < c->start)
            wait_ns = c->start - now;
        else if (cursor == c->nrows || !c->remaining)
            wait_ns = (now < c->end ? c->end : c->deadline) - now;
        uint64_t millis = wait_ns / NS_PER_MS;
        if (!wait_events(c, millis > INT_MAX ? INT_MAX : (int)millis)) {
            c->wait_failed = true;
            return;
        }
        now = now_ns();
        if (now < c->start || now >= c->deadline || !c->remaining)
            continue;
        for (unsigned i = 0; i < RELEASE_BATCH && cursor < c->nrows; ++i) {
            const struct Arrival *a = &c->arrivals[cursor];
            if (a->due > now - c->start)
                break;
            release(c, a->index);
            ++cursor;
        }
    }
}

static bool write_results(FILE *file, const struct Client *c)
{
    unsigned char header[RESULT_HEADER] = "MCRES1";
    unsigned char block[256 * RESULT_ROW] = {0};
    size_t used = 0;
    uint32_t counts[3] = {0};
    put_le(header + 8, c->start);
    bool ok = fwrite(header, 1, sizeof(header), file) == sizeof(header);
    for (uint32_t i = 0; i < c->nrows; ++i) {
        const struct Result *r = &c->results[i];
        unsigned status = VALIDATED;
        if (!r->received)
            status = c->wait_failed || c->conns[c->requests[i].connection].failed ? ERROR : TIMEOUT;
        counts[status]++;
        put_le(block + used, r->attempted);
        put_le(block + used + 8, r->written);
        put_le(block + used + 16, r->received);
        block[used + 24] = (unsigned char)status;
        used += RESULT_ROW;
        if (used == sizeof(block)) {
            ok = ok && fwrite(block, 1, used, file) == used;
            used = 0;
        }
    }
    if (used)
        ok = ok && fwrite(block, 1, used, file) == used;
    if (fclose(file) != 0 || !ok) {
        fprintf(stderr, "cannot write complete result file\n");
        return false;
    }
    if (c->first_fault)
        fprintf(stderr, "connection %u: %s\n", c->fault_conn, c->first_fault);
    if (c->wait_failed)
        fprintf(stderr, "socket readiness wait failed\n");
    if (counts[TIMEOUT] || counts[ERROR] || c->first_fault || c->wait_failed) {
        fprintf(stderr, "results: %u validated, %u timed out, %u socket/protocol errors\n",
                counts[VALIDATED], counts[TIMEOUT], counts[ERROR]);
        return false;
    }
    return true;
}

int main(int argc, char **argv)
{
    uint64_t port;
    struct sockaddr_in address = {.sin_family = AF_INET};
    if (argc != 7 || inet_pton(AF_INET, argv[1], &address.sin_addr) != 1 ||
        !decimal(argv[2], strlen(argv[2]), &port) || port == 0 || port > UINT16_MAX) {
        fprintf(stderr, "usage: usr_client IPv4 PORT PLAN RESULT READY START_FILE\n");
        return EXIT_FAILURE;
    }
    address.sin_port = htons((uint16_t)port);
    struct Client client = {0};
#ifdef __linux__
    client.epoll_fd = -1;
#endif
    FILE *result = NULL;
    bool ran = false, ok = false;
    if (signal(SIGPIPE, SIG_IGN) == SIG_ERR) {
        perror("ignore SIGPIPE");
        return EXIT_FAILURE;
    }
    if (!load_plan(&client, argv[3]))
        goto cleanup;
    init_wire();
    if (!connect_shard(&client, &address))
        goto cleanup;

    int fd = open(argv[4], O_WRONLY | O_CREAT | O_EXCL, 0666);
    if (fd >= 0)
        result = fdopen(fd, "wb");
    if (!result) {
        perror(argv[4]);
        if (fd >= 0)
            close(fd);
        goto cleanup;
    }
    if (!publish_ready(argv[5])) {
        perror(argv[5]);
        goto cleanup;
    }
    if (!await_start(&client, argv[6]))
        goto cleanup;
    run(&client);
    ran = true;

cleanup:
    if (client.conns)
        for (uint32_t i = 0; i < client.nconns; ++i)
            if (client.conns[i].fd >= 0)
                close_conn(&client, i);
    if (ran)
        ok = write_results(result, &client);
    else if (result)
        fclose(result);
#ifdef __linux__
    if (client.epoll_fd >= 0)
        close(client.epoll_fd);
#else
    free(client.pollfds);
#endif
    free(client.conns);
    free(client.results);
    free(client.requests);
    free(client.arrivals);
    return ok ? EXIT_SUCCESS : EXIT_FAILURE;
}

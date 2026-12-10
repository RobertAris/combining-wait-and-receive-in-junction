#define _GNU_SOURCE

#include <arpa/inet.h>
#include <errno.h>
#include <inttypes.h>
#include <limits.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/eventfd.h>
#include <sys/signalfd.h>
#include <sys/socket.h>
#include <unistd.h>

#define REFERENCE_VERSION "junction-reference-1"

enum {
    SLOT_COUNT = 4096,
    PRESENT = 1U << 16,
    KEY_LEN = sizeof("k0000000000000000000") - 1,
    GET_LEN = sizeof("get k0000000000000000000\r\n") - 1,
    SET_HEADER_LEN = sizeof("set k0000000000000000000 0 0 2\r\n") - 1,
    SET_LEN = SET_HEADER_LEN + sizeof("00\r\n") - 1,
    MAX_REPLY = 512,
    EVENT_BATCH = 64,
    ACCEPT_BUDGET = 32,
};

struct connection {
    struct connection *next;
    struct connection **previous;
    int fd;
    uint32_t interest;
    bool read_closed;
    size_t in_start, in_end;
    size_t out_start, out_end;
    unsigned char input[4096];
    unsigned char output[8192];
};

struct counters {
    uint64_t bytes_read, bytes_written;
    uint64_t get_hits, get_misses, cmd_set;
    uint64_t curr_connections;
};

struct worker {
    _Alignas(64) pthread_mutex_t counters_lock;
    struct counters counters;
    struct connection *connections;
    pthread_t thread;
    int listener, epoll;
};

static _Atomic uint32_t slots[SLOT_COUNT];
static struct worker *workers;
static size_t worker_count;
static int stop_fd;
static atomic_bool failed;
static pthread_mutex_t startup_lock = PTHREAD_MUTEX_INITIALIZER;
static bool ready;

static void notify_stop(void)
{
    /* Every worker monitors this level-triggered fd. Leave it readable. */
    uint64_t one = 1;
    ssize_t n;
    do {
        n = write(stop_fd, &one, sizeof(one));
    } while (n < 0 && errno == EINTR);
}

static void worker_error(const char *operation)
{
    perror(operation);
    atomic_store_explicit(&failed, true, memory_order_relaxed);
    notify_stop();
}

static int key_index(const unsigned char *key)
{
    static const char prefix[] = "k000000000000000";
    if (memcmp(key, prefix, sizeof(prefix) - 1) != 0)
        return -1;

    int index = 0;
    for (size_t i = sizeof(prefix) - 1; i < KEY_LEN; ++i) {
        int digit = key[i] - '0';
        if (digit < 0 || digit > 9)
            return -1;
        index = 10 * index + digit;
    }
    return index < SLOT_COUNT ? index : -1;
}

static size_t stats_reply(struct worker *self, unsigned char *out)
{
    struct counters total = {0};

    /* Drop our lock before taking every shard in a common order. A shard
     * stays locked across socket I/O and its accounting, so a stats query
     * after an observed reply also sees the corresponding successful send. */
    pthread_mutex_unlock(&self->counters_lock);
    for (size_t i = 0; i < worker_count; ++i)
        pthread_mutex_lock(&workers[i].counters_lock);
    for (size_t i = 0; i < worker_count; ++i) {
        const struct counters *c = &workers[i].counters;
        total.bytes_read += c->bytes_read;
        total.bytes_written += c->bytes_written;
        total.get_hits += c->get_hits;
        total.get_misses += c->get_misses;
        total.cmd_set += c->cmd_set;
        total.curr_connections += c->curr_connections;
    }
    for (size_t i = worker_count; i > 0; --i)
        pthread_mutex_unlock(&workers[i - 1].counters_lock);
    pthread_mutex_lock(&self->counters_lock);

    int n = snprintf((char *)out, MAX_REPLY,
                     "STAT pid %ld\r\n"
                     "STAT version " REFERENCE_VERSION "\r\n"
                     "STAT curr_connections %" PRIu64 "\r\n"
                     "STAT cmd_get %" PRIu64 "\r\n"
                     "STAT cmd_set %" PRIu64 "\r\n"
                     "STAT get_hits %" PRIu64 "\r\n"
                     "STAT get_misses %" PRIu64 "\r\n"
                     "STAT evictions 0\r\n"
                     "STAT bytes_read %" PRIu64 "\r\n"
                     "STAT bytes_written %" PRIu64 "\r\n"
                     "END\r\n",
                     (long)getpid(), total.curr_connections,
                     total.get_hits + total.get_misses, total.cmd_set,
                     total.get_hits, total.get_misses, total.bytes_read,
                     total.bytes_written);
    if (n < 0 || n >= MAX_REPLY) {
        memcpy(out, "SERVER_ERROR stats\r\n", sizeof("SERVER_ERROR stats\r\n") - 1);
        return sizeof("SERVER_ERROR stats\r\n") - 1;
    }
    return (size_t)n;
}

static size_t get_reply(struct counters *c, unsigned char *out,
                        const unsigned char *key, int index)
{
    uint32_t value = atomic_load_explicit(&slots[index], memory_order_relaxed);
    if (!(value & PRESENT)) {
        ++c->get_misses;
        memcpy(out, "END\r\n", 5);
        return 5;
    }

    ++c->get_hits;
    memcpy(out, "VALUE ", 6);
    memcpy(out + 6, key, KEY_LEN);
    out += 6 + KEY_LEN;
    memcpy(out, " 0 2\r\n", 6);
    out[6] = (unsigned char)(value >> 8);
    out[7] = (unsigned char)value;
    memcpy(out + 8, "\r\nEND\r\n", 7);
    return 6 + KEY_LEN + 15;
}

/* Return true when staging must resume after making room for more replies. */
static bool stage_replies(struct worker *w, struct connection *c)
{
    while (c->in_start < c->in_end) {
        if (sizeof(c->output) - c->out_end < MAX_REPLY)
            return true;

        const unsigned char *row = c->input + c->in_start;
        size_t available = c->in_end - c->in_start;
        size_t scan = available < SET_HEADER_LEN ? available : SET_HEADER_LEN;
        const unsigned char *newline = memchr(row, '\n', scan);
        size_t line = newline ? (size_t)(newline - row) + 1 : 0;
        unsigned char *out = c->output + c->out_end;
        int index;

        if (line == GET_LEN && memcmp(row, "get ", 4) == 0 &&
            row[GET_LEN - 2] == '\r' && (index = key_index(row + 4)) >= 0) {
            c->out_end += get_reply(&w->counters, out, row + 4, index);
            c->in_start += GET_LEN;
        } else if (line == SET_HEADER_LEN && memcmp(row, "set ", 4) == 0 &&
                   memcmp(row + 4 + KEY_LEN, " 0 0 2\r\n", 8) == 0 &&
                   (index = key_index(row + 4)) >= 0) {
            if (available < SET_LEN)
                return false;
            const unsigned char *value = row + SET_HEADER_LEN;
            if (value[2] != '\r' || value[3] != '\n')
                break;
            uint32_t packed = PRESENT | ((uint32_t)value[0] << 8) | value[1];
            atomic_store_explicit(&slots[index], packed, memory_order_relaxed);
            ++w->counters.cmd_set;
            memcpy(out, "STORED\r\n", 8);
            c->out_end += 8;
            c->in_start += SET_LEN;
        } else if (line == sizeof("stats\r\n") - 1 &&
                   memcmp(row, "stats\r\n", line) == 0) {
            c->out_end += stats_reply(w, out);
            c->in_start += line;
        } else if (!newline && available < SET_HEADER_LEN) {
            return false;
        } else {
            break;
        }
    }

    if (c->in_start != c->in_end) {
        memcpy(c->output + c->out_end, "ERROR\r\n", 7);
        c->out_end += 7;
        c->read_closed = true;
    }
    c->in_start = c->in_end = 0;
    return false;
}

static bool receive_input(struct worker *w, struct connection *c)
{
    if (c->in_start) {
        c->in_end -= c->in_start;
        memmove(c->input, c->input + c->in_start, c->in_end);
        c->in_start = 0;
    }
    if (c->in_end == sizeof(c->input))
        return true;

    ssize_t n;
    do {
        n = recv(c->fd, c->input + c->in_end, sizeof(c->input) - c->in_end, 0);
    } while (n < 0 && errno == EINTR);
    if (n < 0)
        return errno == EAGAIN || errno == EWOULDBLOCK;
    c->read_closed = n == 0;
    c->in_end += (size_t)n;
    w->counters.bytes_read += (uint64_t)n;
    return true;
}

static bool send_output(struct worker *w, struct connection *c)
{
    if (!c->out_end)
        return true;

    ssize_t n;
    do {
        n = send(c->fd, c->output + c->out_start, c->out_end - c->out_start,
                 MSG_NOSIGNAL);
    } while (n < 0 && errno == EINTR);
    if (n < 0)
        return errno == EAGAIN || errno == EWOULDBLOCK;
    c->out_start += (size_t)n;
    w->counters.bytes_written += (uint64_t)n;
    if (c->out_start == c->out_end)
        c->out_start = c->out_end = 0;
    return true;
}

static bool service_connection(struct worker *w, struct connection *c,
                               uint32_t events)
{
    if ((events & EPOLLERR) || !send_output(w, c))
        return false;

    bool buffered = false;
    if (!c->out_end) {
        if (!c->read_closed && (events & (EPOLLIN | EPOLLHUP)) &&
            !receive_input(w, c))
            return false;
        buffered = stage_replies(w, c);
        if (!send_output(w, c))
            return false;
    }

    /* Keep an OUT wakeup for staged input even if the last send drained the
     * buffer. Otherwise mute reads while output is backed up. A TCP FIN is
     * readable again when we resume IN, and closes only after reply drain. */
    uint32_t interest = (c->out_end || buffered) ? EPOLLOUT : EPOLLIN;
    if (interest == EPOLLIN && c->read_closed)
        return false;
    if (c->interest != interest) {
        struct epoll_event event = {.events = interest, .data.ptr = c};
        if (epoll_ctl(w->epoll, EPOLL_CTL_MOD, c->fd, &event) < 0) {
            worker_error("epoll_ctl connection MOD");
            return false;
        }
        c->interest = interest;
    }
    return true;
}

static void close_connection(struct worker *w, struct connection *c)
{
    epoll_ctl(w->epoll, EPOLL_CTL_DEL, c->fd, NULL);
    close(c->fd);
    *c->previous = c->next;
    if (c->next)
        c->next->previous = c->previous;
    --w->counters.curr_connections;
    free(c);
}

static bool register_connection(struct worker *w, int fd)
{
    int one = 1;
    if (setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one)) < 0)
        return false;

    struct connection *c = malloc(sizeof(*c));
    if (!c)
        return false;
    *c = (struct connection){.fd = fd, .interest = EPOLLIN};
    struct epoll_event event = {.events = EPOLLIN, .data.ptr = c};
    if (epoll_ctl(w->epoll, EPOLL_CTL_ADD, fd, &event) < 0) {
        int error = errno;
        free(c);
        errno = error;
        return false;
    }

    c->previous = &w->connections;
    c->next = w->connections;
    if (c->next)
        c->next->previous = &c->next;
    w->connections = c;
    ++w->counters.curr_connections;
    return true;
}

static void accept_connections(struct worker *w)
{
    for (int i = 0; i < ACCEPT_BUDGET; ++i) {
        int fd = accept4(w->listener, NULL, NULL, SOCK_NONBLOCK | SOCK_CLOEXEC);
        if (fd < 0) {
            switch (errno) {
            case EAGAIN:
                return;
            /* Linux may return pending network errors on the new socket. */
            case EINTR: case ECONNABORTED: case ENETDOWN: case EPROTO:
            case ENOPROTOOPT: case EHOSTDOWN: case ENONET: case EHOSTUNREACH:
            case EOPNOTSUPP: case ENETUNREACH:
                continue;
            default:
                worker_error("accept4");
                return;
            }
        }
        if (!register_connection(w, fd)) {
            worker_error("register connection");
            close(fd);
            return;
        }
    }
}

static void *run_worker(void *arg)
{
    struct worker *w = arg;
    pthread_mutex_lock(&startup_lock);
    bool started = ready;
    pthread_mutex_unlock(&startup_lock);
    if (!started)
        return NULL;

    struct epoll_event events[EVENT_BATCH];
    for (;;) {
        int n = epoll_wait(w->epoll, events, EVENT_BATCH, -1);
        if (n < 0 && errno == EINTR)
            continue;
        if (n < 0) {
            worker_error("epoll_wait");
            break;
        }
        for (int i = 0; i < n; ++i) {
            struct connection *c = events[i].data.ptr;
            if (events[i].data.ptr == &stop_fd)
                goto drain;

            /* Each connection belongs to this loop alone. A batch contains
             * each registration once, so closing here cannot stale another
             * entry even if accept4 immediately reuses the descriptor. */
            pthread_mutex_lock(&w->counters_lock);
            if (!c)
                accept_connections(w);
            else if (!service_connection(w, c, events[i].events))
                close_connection(w, c);
            pthread_mutex_unlock(&w->counters_lock);
        }
    }

drain:
    pthread_mutex_lock(&w->counters_lock);
    while (w->connections)
        close_connection(w, w->connections);
    pthread_mutex_unlock(&w->counters_lock);
    return NULL;
}

static bool open_listener(struct worker *w, const struct sockaddr *addr,
                          socklen_t addr_len)
{
    w->listener = socket(addr->sa_family, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (w->listener < 0)
        return false;
    int one = 1;
    if (setsockopt(w->listener, SOL_SOCKET, SO_REUSEPORT, &one, sizeof(one)) < 0 ||
        bind(w->listener, addr, addr_len) < 0 || listen(w->listener, SOMAXCONN) < 0)
        return false;

    w->epoll = epoll_create1(EPOLL_CLOEXEC);
    if (w->epoll < 0)
        return false;
    struct epoll_event event = {.events = EPOLLIN, .data.ptr = NULL};
    if (epoll_ctl(w->epoll, EPOLL_CTL_ADD, w->listener, &event) < 0)
        return false;
    event.data.ptr = &stop_fd;
    return epoll_ctl(w->epoll, EPOLL_CTL_ADD, stop_fd, &event) == 0;
}

static bool decimal(const char **arg, unsigned int limit, unsigned int *result)
{
    const char *p = *arg;
    unsigned int value = 0;
    if (*p < '0' || *p > '9')
        return false;
    do {
        unsigned int digit = (unsigned int)(*p - '0');
        if (value > limit / 10 || (value == limit / 10 && digit > limit % 10))
            return false;
        value = 10 * value + digit;
        ++p;
    } while (*p >= '0' && *p <= '9');
    *arg = p;
    *result = value;
    return true;
}

static cpu_set_t *available_cpus(int *capacity, size_t *mask_size)
{
    for (int n = CPU_SETSIZE;; n *= 2) {
        size_t size = CPU_ALLOC_SIZE(n);
        cpu_set_t *mask = CPU_ALLOC(n);
        if (!mask)
            return NULL;
        CPU_ZERO_S(size, mask);
        if (sched_getaffinity(0, size, mask) == 0) {
            *capacity = n;
            *mask_size = size;
            return mask;
        }
        int error = errno;
        CPU_FREE(mask);
        if (error != EINVAL || n > INT_MAX / 2) {
            errno = error;
            return NULL;
        }
    }
}

static size_t parse_cpu_list(const char *p, cpu_set_t *mask, int capacity,
                             size_t mask_size, int *cpus)
{
    size_t n = 0;
    for (;;) {
        unsigned int cpu;
        if (!decimal(&p, (unsigned int)capacity - 1, &cpu) ||
            !CPU_ISSET_S(cpu, mask_size, mask))
            return 0;
        CPU_CLR_S(cpu, mask_size, mask);
        cpus[n++] = (int)cpu;
        if (*p == '\0')
            return n;
        if (*p++ != ',')
            return 0;
    }
}

static bool pthread_ok(int result, const char *operation)
{
    if (result == 0)
        return true;
    fprintf(stderr, "%s: %s\n", operation, strerror(result));
    return false;
}

static int serve(const struct sockaddr *addr, socklen_t addr_len,
                 const int *cpus, cpu_set_t *mask, size_t mask_size)
{
    int status = EXIT_FAILURE;
    size_t initialized = 0, started = 0;
    pthread_attr_t attr;
    sigset_t signals;
    sigemptyset(&signals);
    sigaddset(&signals, SIGTERM);
    sigaddset(&signals, SIGINT);
    if (!pthread_ok(pthread_sigmask(SIG_BLOCK, &signals, NULL), "block signals"))
        return status;

    int signal_fd = signalfd(-1, &signals, SFD_CLOEXEC);
    if (signal_fd < 0) {
        perror("signalfd");
        return status;
    }
    stop_fd = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    if (stop_fd < 0) {
        perror("eventfd");
        goto close_signal;
    }
    workers = aligned_alloc(_Alignof(struct worker), worker_count * sizeof(*workers));
    if (!workers) {
        perror("allocate workers");
        goto close_stop;
    }

    for (size_t i = 0; i < worker_count; ++i) {
        struct worker *w = &workers[i];
        *w = (struct worker){.listener = -1, .epoll = -1};
        if (!pthread_ok(pthread_mutex_init(&w->counters_lock, NULL), "init counters lock"))
            goto cleanup;
        ++initialized;
        if (!open_listener(w, addr, addr_len)) {
            perror("open worker listener");
            goto cleanup;
        }
    }

    if (!pthread_ok(pthread_attr_init(&attr), "init thread attributes"))
        goto cleanup;
    pthread_mutex_lock(&startup_lock);
    for (size_t i = 0; i < worker_count; ++i) {
        struct worker *w = &workers[i];
        CPU_ZERO_S(mask_size, mask);
        CPU_SET_S(cpus[i], mask_size, mask);
        if (!pthread_ok(pthread_attr_setaffinity_np(&attr, mask_size, mask), "set worker affinity") ||
            !pthread_ok(pthread_create(&w->thread, &attr, run_worker, w), "create worker"))
            goto release_workers;
        ++started;
        if (!pthread_ok(pthread_getaffinity_np(w->thread, mask_size, mask), "read worker affinity"))
            goto release_workers;
        if (CPU_COUNT_S(mask_size, mask) != 1 || !CPU_ISSET_S(cpus[i], mask_size, mask)) {
            fprintf(stderr, "CPU %d unavailable for singleton worker affinity\n", cpus[i]);
            goto release_workers;
        }
        char name[16];
        snprintf(name, sizeof(name), "fr-w%02d", cpus[i]);
        if (!pthread_ok(pthread_setname_np(w->thread, name), "name worker"))
            goto release_workers;
    }
    ready = true;

release_workers:
    pthread_mutex_unlock(&startup_lock);
    pthread_attr_destroy(&attr);
    if (ready) {
        struct pollfd shutdown[] = {{.fd = signal_fd, .events = POLLIN},
                                    {.fd = stop_fd, .events = POLLIN}};
        int n;
        do {
            n = poll(shutdown, 2, -1);
        } while (n < 0 && errno == EINTR);
        if (n < 0)
            perror("poll shutdown");
        else if (shutdown[0].revents & POLLIN)
            status = EXIT_SUCCESS;
        notify_stop();
    }
    for (size_t i = 0; i < started; ++i)
        pthread_join(workers[i].thread, NULL);
    if (atomic_load_explicit(&failed, memory_order_relaxed))
        status = EXIT_FAILURE;

cleanup:
    for (size_t i = 0; i < initialized; ++i) {
        if (workers[i].epoll >= 0)
            close(workers[i].epoll);
        if (workers[i].listener >= 0)
            close(workers[i].listener);
        pthread_mutex_destroy(&workers[i].counters_lock);
    }
    free(workers);
close_stop:
    close(stop_fd);
close_signal:
    close(signal_fd);
    return status;
}

int main(int argc, char **argv)
{
    if (argc != 4) {
        fprintf(stderr, "usage: %s ADDRESS PORT CPU_LIST\n", argv[0]);
        return EXIT_FAILURE;
    }

    unsigned int port;
    const char *port_arg = argv[2];
    if (!decimal(&port_arg, 65535, &port) || *port_arg || port == 0) {
        fprintf(stderr, "invalid TCP port\n");
        return EXIT_FAILURE;
    }
    struct sockaddr_in addr4 = {.sin_family = AF_INET, .sin_port = htons(port)};
    struct sockaddr_in6 addr6 = {.sin6_family = AF_INET6, .sin6_port = htons(port)};
    const struct sockaddr *addr;
    socklen_t addr_len;
    if (inet_pton(AF_INET, argv[1], &addr4.sin_addr) == 1) {
        addr = (const struct sockaddr *)&addr4;
        addr_len = sizeof(addr4);
    } else if (inet_pton(AF_INET6, argv[1], &addr6.sin6_addr) == 1) {
        addr = (const struct sockaddr *)&addr6;
        addr_len = sizeof(addr6);
    } else {
        fprintf(stderr, "invalid IP address\n");
        return EXIT_FAILURE;
    }

    int capacity;
    size_t mask_size;
    cpu_set_t *mask = available_cpus(&capacity, &mask_size);
    if (!mask) {
        perror("available CPU affinity");
        return EXIT_FAILURE;
    }
    int *cpus = calloc((size_t)CPU_COUNT_S(mask_size, mask), sizeof(*cpus));
    int status = EXIT_FAILURE;
    if (!cpus) {
        perror("allocate CPU list");
    } else {
        worker_count = parse_cpu_list(argv[3], mask, capacity, mask_size, cpus);
        if (worker_count)
            status = serve(addr, addr_len, cpus, mask, mask_size);
        else
            fprintf(stderr, "invalid CPU list or unavailable CPU\n");
    }
    free(cpus);
    CPU_FREE(mask);
    return status;
}

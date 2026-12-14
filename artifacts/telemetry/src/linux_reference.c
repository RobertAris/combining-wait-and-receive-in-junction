#define _GNU_SOURCE

#include <endian.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <netdb.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <pthread.h>
#include <sched.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/eventfd.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

enum {
    STREAMS = 256, ACTIVE = 64, WORKERS = 16, CUTS = 6, BATCH = 8,
    RECORD = 64, READ_BYTES = 4096, HEADER = 5, CONTROL_LINE = 192,
    PINGS = 32, MEASURE_MS = 5000, DRAIN_MS = 4000, SETUP_MS = 30000
};

#define SECOND UINT64_C(1000000000)
#define MILLISECOND UINT64_C(1000000)
#define MIX UINT64_C(11400714819323198485)
#define WORD UINT64_C(6364136223846793005)

enum phase { STARTING, WARMUP, MEASURING, STOPPING };

struct config {
    const char *bind, *output, *fixture;
    int port, cpus[WORKERS];
    uint64_t seed, warm, count, measure_ms, drain_ms, setup_ms;
};

struct tally {
    uint64_t count, digest, bytes, reads;
};

struct bounds {
    uint64_t post_parse, lower, upper;
};

struct stream {
    int fd, error;
    bool registered, eof;
    const char *fault;
    uint8_t tail[RECORD];
    size_t pending;
    struct tally warm, measured;
    struct bounds cut[CUTS], drain;
};

struct run;

struct worker {
    struct run *run;
    pthread_t thread;
    int index, epoll, wake, cpu_start, cpu_end, error;
    bool started, affinity_start, affinity_end;
    uint64_t cpu_ns, dispatches, waits_lower[BATCH + 1], waits_upper[BATCH + 1];
};

struct run {
    struct config config;
    struct stream streams[STREAMS];
    struct worker workers[WORKERS];
    pthread_mutex_t mutex;
    pthread_cond_t progress;
    atomic_int phase;
    int ready_workers, warm_workers;
    bool setup_failed, armed, finished, final_requested;
    unsigned registered, pre_pings, post_pings;
    uint64_t epoch, cut[CUTS], measure_end, drain_end, stopped, coordinator_cpu_ns;
    const char *stage;
    int error;
};

struct control {
    int fd;
    char data[CONTROL_LINE];
    size_t used;
};

static uint64_t clock_ns(clockid_t clock)
{
    struct timespec ts;
    if (clock_gettime(clock, &ts) != 0) {
        perror("clock_gettime");
        abort();
    }
    return (uint64_t)ts.tv_sec * SECOND + (uint64_t)ts.tv_nsec;
}

static uint64_t now_ns(void)
{
    return clock_ns(CLOCK_MONOTONIC);
}

static struct timespec time_spec(uint64_t ns)
{
    return (struct timespec){.tv_sec = (time_t)(ns / SECOND),
                             .tv_nsec = (long)(ns % SECOND)};
}

static uint64_t setup_deadline(const struct run *run)
{
    return now_ns() + run->config.setup_ms * MILLISECOND;
}

static bool decimal(const char *text, const char **end, uint64_t *result)
{
    uint64_t value = 0;
    const char *p = text;
    for (; *p >= '0' && *p <= '9'; ++p) {
        unsigned digit = (unsigned)(*p - '0');
        if (value > (UINT64_MAX - digit) / 10)
            return false;
        value = value * 10 + digit;
    }
    *end = p;
    *result = value;
    return p != text;
}

static bool cpu_list(const char *text, int *cpus)
{
    cpu_set_t seen;
    CPU_ZERO(&seen);
    for (int i = 0; i < WORKERS; ++i) {
        uint64_t cpu;
        const char *end;
        if (!decimal(text, &end, &cpu) || cpu >= CPU_SETSIZE || CPU_ISSET(cpu, &seen))
            return false;
        if (*end != (i + 1 == WORKERS ? '\0' : ','))
            return false;
        cpus[i] = (int)cpu;
        CPU_SET(cpu, &seen);
        text = end + 1;
    }
    return true;
}

static void usage(FILE *file, const char *program)
{
    fprintf(file,
            "Usage: %s --bind NUMERIC_ADDRESS --port PORT --seed UINT64\n"
            "       --warmup-per-stream N --count-per-stream N --output FRESH_FILE\n"
            "       --worker-cpus CPU0,...,CPU15 [--measure-ms 5000 --drain-ms 4000]\n"
            "       [--fixture NAME --measure-ms MS --drain-ms MS --setup-ms MS]\n"
            "       %s --help\n", program, program);
}

static bool arguments(int argc, char **argv, struct config *config)
{
    enum { BIND, PORT, SEED, WARM, COUNT, OUTPUT, CPUS, MEASURE, DRAIN, FIXTURE, SETUP };
    static const char *const options[] = {
        "--bind", "--port", "--seed", "--warmup-per-stream", "--count-per-stream",
        "--output", "--worker-cpus", "--measure-ms", "--drain-ms", "--fixture", "--setup-ms"
    };
    unsigned seen = 0;
    *config = (struct config){.measure_ms = MEASURE_MS, .drain_ms = DRAIN_MS,
                              .setup_ms = SETUP_MS};
    for (int arg = 1; arg + 1 < argc; arg += 2) {
        unsigned opt = 0;
        while (opt < sizeof(options) / sizeof(*options) && strcmp(argv[arg], options[opt]))
            ++opt;
        if (opt == sizeof(options) / sizeof(*options) || (seen & (1u << opt)))
            return false;
        seen |= 1u << opt;
        const char *value = argv[arg + 1];
        if (!*value)
            return false;
        if (opt == BIND)
            config->bind = value;
        else if (opt == OUTPUT)
            config->output = value;
        else if (opt == FIXTURE)
            config->fixture = value;
        else if (opt == CPUS) {
            if (!cpu_list(value, config->cpus))
                return false;
        } else {
            const char *end;
            uint64_t number;
            if (!decimal(value, &end, &number) || *end)
                return false;
            switch (opt) {
            case PORT:
                if (!number || number >= 65535)
                    return false;
                config->port = (int)number;
                break;
            case SEED: config->seed = number; break;
            case WARM: config->warm = number; break;
            case COUNT: config->count = number; break;
            case MEASURE: config->measure_ms = number; break;
            case DRAIN: config->drain_ms = number; break;
            case SETUP: config->setup_ms = number; break;
            }
        }
    }
    if (!(argc & 1) || (seen & ((1u << (CPUS + 1)) - 1)) != ((1u << (CPUS + 1)) - 1))
        return false;
    if (config->warm > UINT64_MAX / (ACTIVE * RECORD) ||
        config->count > UINT64_MAX / (ACTIVE * RECORD))
        return false;
    if (config->fixture)
        return config->measure_ms > 0 && config->measure_ms <= MEASURE_MS &&
               config->drain_ms > 0 && config->drain_ms <= DRAIN_MS &&
               config->setup_ms > 0 && config->setup_ms <= SETUP_MS;
    return config->measure_ms == MEASURE_MS && config->drain_ms == DRAIN_MS &&
           !(seen & (1u << SETUP));
}

static int poll_until(struct pollfd *fds, nfds_t count, uint64_t deadline)
{
    for (;;) {
        uint64_t now = now_ns();
        if (now >= deadline)
            return ETIMEDOUT;
        struct timespec timeout = time_spec(deadline - now);
        int result = ppoll(fds, count, &timeout, NULL);
        if (result > 0)
            return now_ns() < deadline ? 0 : ETIMEDOUT;
        if (result < 0 && errno != EINTR)
            return errno;
    }
}

static int listen_on(const char *address, int port)
{
    struct addrinfo hint = {.ai_family = AF_UNSPEC, .ai_socktype = SOCK_STREAM,
                            .ai_flags = AI_NUMERICHOST | AI_NUMERICSERV};
    struct addrinfo *resolved;
    char service[6];
    snprintf(service, sizeof(service), "%u", (unsigned)port);
    if (getaddrinfo(address, service, &hint, &resolved) != 0) {
        errno = EINVAL;
        return -1;
    }
    int fd = socket(resolved->ai_family, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    int yes = 1;
    if (fd >= 0 && (setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes)) < 0 ||
                    bind(fd, resolved->ai_addr, resolved->ai_addrlen) < 0 ||
                    listen(fd, STREAMS) < 0)) {
        int error = errno;
        close(fd);
        errno = error;
        fd = -1;
    }
    freeaddrinfo(resolved);
    return fd;
}

static int accept_control(int listener, struct control *control, uint64_t deadline)
{
    struct pollfd pollfd = {.fd = listener, .events = POLLIN};
    for (;;) {
        int error = poll_until(&pollfd, 1, deadline);
        if (error)
            return error;
        int fd = accept4(listener, NULL, NULL, SOCK_NONBLOCK | SOCK_CLOEXEC);
        if (fd >= 0) {
            control->fd = fd;
            int yes = 1;
            return setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &yes, sizeof(yes)) < 0 ? errno : 0;
        }
        if (errno != EAGAIN && errno != EINTR)
            return errno;
    }
}

struct registration {
    uint8_t header[HEADER];
    size_t used;
};

static int register_data(struct run *run, int listener, uint64_t deadline)
{
    struct pollfd fds[STREAMS + 1] = {{.fd = listener, .events = POLLIN}};
    struct registration registrations[STREAMS] = {0};
    unsigned accepted = 0;
    int error = 0;
    while (run->registered < STREAMS && !error) {
        error = poll_until(fds, accepted + 1, deadline);
        if (error)
            break;
        for (unsigned i = 1; i <= accepted && !error; ++i) {
            if (!fds[i].revents)
                continue;
            struct registration *r = &registrations[i - 1];
            ssize_t n = recv(fds[i].fd, r->header + r->used, HEADER - r->used, 0);
            if (n < 0) {
                if (errno != EAGAIN && errno != EINTR)
                    error = errno;
            } else if (!n) {
                error = EPROTO;
            } else if ((r->used += (size_t)n) == HEADER) {
                uint32_t id;
                memcpy(&id, r->header + 1, sizeof(id));
                id = le32toh(id);
                if (r->header[0] != 'H' || id >= STREAMS)
                    error = EPROTO;
                else if (run->streams[id].registered)
                    error = EEXIST;
                else {
                    run->streams[id].fd = fds[i].fd;
                    run->streams[id].registered = true;
                    fds[i].fd = -1;
                    ++run->registered;
                }
            }
        }
        if (!error && fds[0].revents && accepted < STREAMS) {
            int fd = accept4(listener, NULL, NULL, SOCK_NONBLOCK | SOCK_CLOEXEC);
            if (fd >= 0)
                fds[++accepted] = (struct pollfd){.fd = fd, .events = POLLIN};
            else if (errno != EAGAIN && errno != EINTR)
                error = errno;
        }
        if (accepted == STREAMS)
            fds[0].fd = -1;
    }
    for (unsigned i = 1; i <= accepted; ++i)
        if (fds[i].fd >= 0)
            close(fds[i].fd);
    return error;
}

static int send_control(struct control *control, const char *data, size_t len,
                        uint64_t deadline)
{
    while (len) {
        if (now_ns() >= deadline)
            return ETIMEDOUT;
        ssize_t n = send(control->fd, data, len, MSG_NOSIGNAL);
        if (n > 0) {
            data += n;
            len -= (size_t)n;
        } else if (!n) {
            return EPIPE;
        } else if (errno == EAGAIN) {
            struct pollfd fd = {.fd = control->fd, .events = POLLOUT};
            int error = poll_until(&fd, 1, deadline);
            if (error)
                return error;
        } else if (errno != EINTR) {
            return errno;
        }
    }
    return 0;
}

static int control_line(struct control *control, char line[CONTROL_LINE],
                        uint64_t deadline)
{
    for (;;) {
        if (now_ns() >= deadline)
            return ETIMEDOUT;
        char *lf = memchr(control->data, '\n', control->used);
        if (lf) {
            size_t len = (size_t)(lf - control->data);
            if (memchr(control->data, '\0', len))
                return EPROTO;
            memcpy(line, control->data, len);
            line[len] = '\0';
            control->used -= len + 1;
            memmove(control->data, lf + 1, control->used);
            return 0;
        }
        if (control->used == sizeof(control->data))
            return EMSGSIZE;
        struct pollfd fd = {.fd = control->fd, .events = POLLIN};
        int error = poll_until(&fd, 1, deadline);
        if (error)
            return error;
        ssize_t n = recv(control->fd, control->data + control->used,
                         sizeof(control->data) - control->used, 0);
        if (n > 0)
            control->used += (size_t)n;
        else if (!n)
            return ECONNRESET;
        else if (errno != EAGAIN && errno != EINTR)
            return errno;
    }
}

static int clock_reply(struct control *control, uint64_t deadline)
{
    char reply[64];
    int len = snprintf(reply, sizeof(reply), "PONG %" PRIu64 "\n", now_ns());
    return send_control(control, reply, (size_t)len, deadline);
}

static void close_stream(struct worker *worker, struct stream *stream)
{
    if (stream->fd >= 0) {
        epoll_ctl(worker->epoll, EPOLL_CTL_DEL, stream->fd, NULL);
        close(stream->fd);
        stream->fd = -1;
    }
}

static void fail_setup(struct run *run)
{
    pthread_mutex_lock(&run->mutex);
    run->setup_failed = true;
    pthread_cond_broadcast(&run->progress);
    pthread_mutex_unlock(&run->mutex);
}

static void stream_fault(struct worker *worker, struct stream *stream,
                         const char *fault, int error, bool measured)
{
    stream->fault = fault;
    stream->error = error;
    close_stream(worker, stream);
    if (!measured)
        fail_setup(worker->run);
}

static uint64_t get_word(const uint8_t *bytes)
{
    uint64_t word;
    memcpy(&word, bytes, sizeof(word));
    return le64toh(word);
}

static const char *validate(const uint8_t *record, unsigned id,
                            uint64_t seed, struct tally *tally)
{
    if (get_word(record) != id)
        return "stream_id";
    if (get_word(record + 8) != tally->count)
        return "sequence";

    uint64_t base = seed ^ id ^ (tally->count * MIX);
    uint64_t final = 0;
    for (unsigned j = 0; j < 6; ++j) {
        final = get_word(record + 16 + 8 * j);
        if (final != (base ^ ((j + 1) * WORD)))
            return "payload";
    }
    tally->digest += final;
    ++tally->count;
    return NULL;
}

static const char *parse_bytes(struct stream *stream, unsigned id, uint64_t seed,
                               struct tally *tally, uint64_t quota,
                               const uint8_t *buf, size_t len, bool measured)
{
    while (len) {
        if (tally->count == quota)
            return measured ? "excess_records" : "warmup_overlap";
        if (stream->pending || len < RECORD) {
            size_t take = RECORD - stream->pending;
            if (take > len)
                take = len;
            memcpy(stream->tail + stream->pending, buf, take);
            stream->pending += take;
            buf += take;
            len -= take;
            if (stream->pending < RECORD)
                break;
            stream->pending = 0;
            const char *fault = validate(stream->tail, id, seed, tally);
            if (fault)
                return fault;
        } else {
            const char *fault = validate(buf, id, seed, tally);
            if (fault)
                return fault;
            buf += RECORD;
            len -= RECORD;
        }
    }
    return NULL;
}

static bool read_stream(struct worker *worker, unsigned id, bool measured,
                        unsigned *warm_remaining)
{
    struct run *run = worker->run;
    struct stream *stream = &run->streams[id];
    struct tally *tally = measured ? &stream->measured : &stream->warm;
    uint64_t quota = measured ? run->config.count : run->config.warm;
    uint8_t buffer[READ_BYTES];
    ssize_t n = recv(stream->fd, buffer, sizeof(buffer), 0);
    if (n < 0) {
        int error = errno;
        if (error != EAGAIN && error != EINTR)
            stream_fault(worker, stream, "recv", error, measured);
        return false;
    }
    if (!n) {
        stream->eof = true;
        if (stream->pending)
            stream_fault(worker, stream, "partial_eof", EPROTO, measured);
        else if (!measured)
            stream_fault(worker, stream, "early_eof", EPROTO, false);
        else
            close_stream(worker, stream);
        return false;
    }

    ++tally->reads;
    tally->bytes += (uint64_t)n;
    bool warming_stream = !measured && id < ACTIVE && tally->count < quota;
    const char *fault;
    if (id >= ACTIVE)
        fault = "idle_data";
    else
        fault = parse_bytes(stream, id, run->config.seed, tally, quota,
                            buffer, (size_t)n, measured);
    if (fault)
        stream_fault(worker, stream, fault, EPROTO, measured);
    else if (warming_stream && tally->count == quota)
        --*warm_remaining;
    return true;
}

static void account(struct bounds *bound, uint64_t epoch, uint64_t cutoff,
                    uint64_t before, uint64_t after, uint64_t count)
{
    if (after < epoch || cutoff == epoch)
        return;
    if (after < cutoff) {
        bound->post_parse += count;
        if (before >= epoch)
            bound->lower += count;
    }
    if (before < cutoff)
        bound->upper += count;
}

static int check_affinity(int requested, int *actual, bool *verified)
{
    cpu_set_t mask;
    int error = pthread_getaffinity_np(pthread_self(), sizeof(mask), &mask);
    *actual = sched_getcpu();
    if (error)
        return error;
    if (*actual < 0)
        return errno;
    *verified = *actual == requested && CPU_COUNT(&mask) == 1 && CPU_ISSET(requested, &mask);
    return *verified ? 0 : EINVAL;
}

static int prepare_worker(struct worker *worker)
{
    struct run *run = worker->run;
    int requested = run->config.cpus[worker->index];
    cpu_set_t mask;
    CPU_ZERO(&mask);
    CPU_SET(requested, &mask);
    int error = pthread_setaffinity_np(pthread_self(), sizeof(mask), &mask);
    if (error)
        return error;
    error = check_affinity(requested, &worker->cpu_start, &worker->affinity_start);
    if (error)
        return error;

    struct epoll_event event = {.events = EPOLLIN, .data.u32 = STREAMS};
    if (epoll_ctl(worker->epoll, EPOLL_CTL_ADD, worker->wake, &event) < 0)
        return errno;
    event.events = EPOLLIN | EPOLLRDHUP;
    for (unsigned id = (unsigned)worker->index; id < STREAMS; id += WORKERS) {
        event.data.u32 = id;
        if (epoll_ctl(worker->epoll, EPOLL_CTL_ADD, run->streams[id].fd, &event) < 0)
            return errno;
    }
    return 0;
}

static void dispatch_loop(struct worker *worker)
{
    struct run *run = worker->run;
    unsigned warm_remaining = run->config.warm ? ACTIVE / WORKERS : 0;
    bool warm_reported = false;
    while (atomic_load(&run->phase) != STOPPING) {
        if (!warm_reported && warm_remaining == 0) {
            pthread_mutex_lock(&run->mutex);
            ++run->warm_workers;
            pthread_cond_broadcast(&run->progress);
            pthread_mutex_unlock(&run->mutex);
            warm_reported = true;
        }
        if (atomic_load(&run->phase) == MEASURING && now_ns() >= run->drain_end)
            break;
        struct epoll_event events[BATCH];
        uint64_t before = now_ns();
        int ready = epoll_wait(worker->epoll, events, BATCH, -1);
        if (ready < 0) {
            if (errno == EINTR)
                continue;
            worker->error = errno;
            fail_setup(run);
            break;
        }
        int phase = atomic_load(&run->phase);
        if (phase == STOPPING)
            break;
        bool measured = phase == MEASURING;
        uint64_t awake = now_ns();
        if (measured && awake >= run->drain_end)
            break;

        uint64_t completed[BATCH];
        unsigned positive = 0;
        for (int i = 0; i < ready; ++i) {
            unsigned id = events[i].data.u32;
            if (id == STREAMS) {
                uint64_t notification;
                ssize_t ignored = read(worker->wake, &notification, sizeof(notification));
                (void)ignored;
                completed[i] = 0;
                continue;
            }
            struct stream *stream = &run->streams[id];
            uint64_t previous = stream->measured.count;
            positive += read_stream(worker, id, measured, &warm_remaining);
            completed[i] = stream->measured.count - previous;
        }
        if (!measured || !positive)
            continue;

        uint64_t after = now_ns();
        ++worker->dispatches;
        if (before >= run->epoch && after < run->measure_end)
            ++worker->waits_lower[positive];
        if (before < run->measure_end && after >= run->epoch)
            ++worker->waits_upper[positive];
        for (int i = 0; i < ready; ++i) {
            if (!completed[i])
                continue;
            struct stream *stream = &run->streams[events[i].data.u32];
            for (unsigned cut = 0; cut < CUTS; ++cut)
                account(&stream->cut[cut], run->epoch, run->cut[cut], before, after, completed[i]);
            account(&stream->drain, run->epoch, run->drain_end, before, after, completed[i]);
        }
    }
}

static void *work(void *arg)
{
    struct worker *worker = arg;
    struct run *run = worker->run;
    uint64_t cpu_begin = clock_ns(CLOCK_THREAD_CPUTIME_ID);
    worker->error = prepare_worker(worker);
    pthread_mutex_lock(&run->mutex);
    if (worker->error)
        run->setup_failed = true;
    else
        ++run->ready_workers;
    pthread_cond_broadcast(&run->progress);
    while (!worker->error && atomic_load(&run->phase) == STARTING)
        pthread_cond_wait(&run->progress, &run->mutex);
    pthread_mutex_unlock(&run->mutex);

    if (!worker->error)
        dispatch_loop(worker);
    if (worker->affinity_start) {
        int error = check_affinity(run->config.cpus[worker->index],
                                   &worker->cpu_end, &worker->affinity_end);
        if (!worker->error)
            worker->error = error;
    }
    for (unsigned id = (unsigned)worker->index; id < STREAMS; id += WORKERS)
        close_stream(worker, &run->streams[id]);
    worker->cpu_ns = clock_ns(CLOCK_THREAD_CPUTIME_ID) - cpu_begin;
    return NULL;
}

static int start_workers(struct run *run)
{
    for (int i = 0; i < WORKERS; ++i) {
        struct worker *worker = &run->workers[i];
        worker->epoll = epoll_create1(EPOLL_CLOEXEC);
        if (worker->epoll < 0)
            return errno;
        worker->wake = eventfd(0, EFD_CLOEXEC | EFD_NONBLOCK);
        if (worker->wake < 0)
            return errno;
        int error = pthread_create(&worker->thread, NULL, work, worker);
        if (error)
            return error;
        worker->started = true;
    }
    return 0;
}

static int wait_workers(struct run *run, const int *count, uint64_t deadline)
{
    struct timespec timeout = time_spec(deadline);
    int error = 0;
    pthread_mutex_lock(&run->mutex);
    while (!run->setup_failed && *count < WORKERS && !error)
        error = pthread_cond_timedwait(&run->progress, &run->mutex, &timeout);
    if (!error && run->setup_failed)
        error = EPROTO;
    if (!error && now_ns() >= deadline)
        error = ETIMEDOUT;
    pthread_mutex_unlock(&run->mutex);
    return error;
}

static void change_phase(struct run *run, enum phase phase)
{
    pthread_mutex_lock(&run->mutex);
    atomic_store(&run->phase, phase);
    pthread_cond_broadcast(&run->progress);
    pthread_mutex_unlock(&run->mutex);
    if (phase == WARMUP)
        return;
    for (int i = 0; i < WORKERS; ++i) {
        struct worker *worker = &run->workers[i];
        if (!worker->started)
            continue;
        uint64_t one = 1;
        ssize_t sent;
        do {
            sent = write(worker->wake, &one, sizeof(one));
        } while (sent < 0 && errno == EINTR);
    }
}

static void stop_workers(struct run *run)
{
    if (atomic_load(&run->phase) == STOPPING)
        return;
    change_phase(run, STOPPING);
    for (int i = 0; i < WORKERS; ++i) {
        struct worker *worker = &run->workers[i];
        if (worker->started)
            pthread_join(worker->thread, NULL);
        if (worker->epoll >= 0)
            close(worker->epoll);
        if (worker->wake >= 0)
            close(worker->wake);
    }
    for (unsigned id = 0; id < STREAMS; ++id)
        if (run->streams[id].fd >= 0)
            close(run->streams[id].fd);
}

static int exchange(struct run *r, struct control *c, bool post)
{
    unsigned *pings = post ? &r->post_pings : &r->pre_pings;
    uint64_t deadline = setup_deadline(r);
    for (;;) {
        char line[CONTROL_LINE];
        int error = control_line(c, line, deadline);
        if (error) return error;
        if (strcmp(line, "PING") == 0 && *pings < 256) {
            error = clock_reply(c, deadline);
            if (error) return error;
            ++*pings;
            continue;
        }
        if (*pings < PINGS) return EPROTO;
        if (post) {
            if (strcmp(line, "FINAL") != 0) return EPROTO;
            r->final_requested = true;
            return 0;
        }
        const char *end;
        uint64_t epoch, now = now_ns();
        if (strncmp(line, "ARM ", 4) || !decimal(line + 4, &end, &epoch) || *end ||
            epoch <= now || epoch - now > 10 * SECOND) return EPROTO;
        r->epoch = epoch;
        for (unsigned i = 0; i < CUTS; ++i)
            r->cut[i] = epoch + (r->config.measure_ms * MILLISECOND * i) / (CUTS - 1);
        r->measure_end = r->cut[CUTS - 1];
        r->drain_end = r->measure_end + r->config.drain_ms * MILLISECOND;
        r->armed = true;
        change_phase(r, MEASURING);
        char answer[64];
        int len = snprintf(answer, sizeof(answer), "ARMED %" PRIu64 "\n", epoch);
        return send_control(c, answer, (size_t)len, epoch);
    }
}

static int serve(struct run *r, struct control *c, int ctrl, int data)
{
    r->stage = "control_accept";
    int error = accept_control(ctrl, c, setup_deadline(r));
    if (error) return error;
    r->stage = "register";
    error = register_data(r, data, setup_deadline(r));
    if (error) return error;
    r->stage = "workers";
    error = start_workers(r);
    if (error) return error;
    error = wait_workers(r, &r->ready_workers, setup_deadline(r));
    if (error) return error;
    change_phase(r, WARMUP);
    r->stage = "warmup";
    error = send_control(c, "READY\n", 6, setup_deadline(r));
    if (error) return error;
    error = wait_workers(r, &r->warm_workers, setup_deadline(r));
    if (error) return error;
    error = send_control(c, "WARMED\n", 7, setup_deadline(r));
    if (error) return error;
    r->stage = "arm";
    error = exchange(r, c, false);
    if (error) return error;
    r->stage = "service";
    struct timespec end = time_spec(r->drain_end);
    do { error = clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &end, NULL); } while (error == EINTR);
    if (error) return error;
    stop_workers(r);
    r->stopped = now_ns();
    r->finished = true;
    r->stage = "final";
    error = send_control(c, "FINISHED\n", 9, setup_deadline(r));
    if (error) return error;
    return exchange(r, c, true);
}

static bool report(FILE *f, const struct run *r)
{
    uint64_t total = 0, warm = 0;
    unsigned eof = 0, errors = (r->error != 0);
    struct bounds roles[2][CUTS] = {{{0}}};
    for (unsigned i = 0; i < STREAMS; ++i) {
        const struct stream *s = &r->streams[i];
        total += s->measured.count;
        warm += s->warm.count;
        eof += s->eof;
        errors += (s->fault != NULL || s->error || s->pending);
        if (i >= ACTIVE) continue;
        for (unsigned k = 0; k < CUTS; ++k) {
            roles[i / 32][k].lower += s->cut[k].lower;
            roles[i / 32][k].upper += s->cut[k].upper;
        }
    }
    for (unsigned i = 0; i < WORKERS; ++i) errors += r->workers[i].error != 0;
    const uint64_t intended = ACTIVE * r->config.count;
    const bool complete = !errors && total == intended && eof == STREAMS &&
        warm == ACTIVE * r->config.warm && r->final_requested;
    fprintf(f, "{\"schema_version\":1,\"mode\":\"linux-reference\",\"status\":\"%s\","
            "\"stage\":\"%s\",\"error_count\":%u,\"errno\":%d,\"registered_streams\":%u,"
            "\"eof_streams\":%u,\"seed\":%" PRIu64 ",\"warmup_per_stream\":%" PRIu64
            ",\"count_per_stream\":%" PRIu64 ",\"intended_records\":%" PRIu64
            ",\"epoch_ns\":%" PRIu64 ",\"measure_end_ns\":%" PRIu64 ",\"drain_end_ns\":%" PRIu64
            ",\"measure_ns\":%" PRIu64 ",\"drain_ns\":%" PRIu64 ",\"pre_pings\":%u,\"post_pings\":%u,"
            "\"clock_domain\":\"linux_monotonic\",\"validated\":{\"total\":%" PRIu64
            ",\"warmup_total\":%" PRIu64 ",\"edges\":[",
            errors ? "error" : complete ? "ok" : "incomplete", r->stage, errors, r->error,
            r->registered, eof, r->config.seed, r->config.warm, r->config.count, intended,
            r->epoch, r->measure_end, r->drain_end, r->config.measure_ms * MILLISECOND,
            r->config.drain_ms * MILLISECOND, r->pre_pings, r->post_pings, total, warm);
    for (unsigned k = 0; k < CUTS; ++k) {
        const struct bounds *a = &roles[0][k], *b = &roles[1][k];
        fprintf(f, "%s{\"guest_ns\":%" PRIu64 ",\"offset_ns\":%" PRIu64
                ",\"cumulative\":{\"lower\":%" PRIu64 ",\"upper\":%" PRIu64 "},"
                "\"A\":{\"lower\":%" PRIu64 ",\"upper\":%" PRIu64 "},"
                "\"B\":{\"lower\":%" PRIu64 ",\"upper\":%" PRIu64 "}}",
                k ? "," : "", r->cut[k], r->cut[k] - r->epoch, a->lower + b->lower,
                a->upper + b->upper, a->lower, a->upper, b->lower, b->upper);
    }
    fprintf(f, "],\"in_window\":{\"lower\":%" PRIu64 ",\"upper\":%" PRIu64 "}},\"workers\":[",
            roles[0][CUTS-1].lower + roles[1][CUTS-1].lower,
            roles[0][CUTS-1].upper + roles[1][CUTS-1].upper);
    for (int i = 0; i < WORKERS; ++i) {
        const struct worker *w = &r->workers[i];
        fprintf(f, "%s{\"index\":%d,\"requested_cpu\":%d,\"start_cpu\":%d,\"end_cpu\":%d,"
                "\"pinned_start\":%s,\"pinned_end\":%s,\"cpu_ns\":%" PRIu64 ",\"error\":%d}",
                i ? "," : "", i, r->config.cpus[i], w->cpu_start, w->cpu_end,
                w->affinity_start ? "true" : "false", w->affinity_end ? "true" : "false",
                w->cpu_ns, w->error);
    }
    fputs("],\"streams\":[", f);
    for (unsigned i = 0; i < STREAMS; ++i) {
        const struct stream *s = &r->streams[i];
        fprintf(f, "%s{\"id\":%u,\"count\":%" PRIu64 ",\"digest\":%" PRIu64
                ",\"warmup_count\":%" PRIu64 ",\"warmup_digest\":%" PRIu64 ",\"eof\":%s,"
                "\"partial_bytes\":%zu,\"receive_errno\":%d,\"invalid\":",
                i ? "," : "", i, s->measured.count, s->measured.digest, s->warm.count,
                s->warm.digest, s->eof ? "true" : "false", s->pending, s->error);
        if (s->fault) fprintf(f, "\"%s\"}", s->fault); else fputs("null}", f);
    }
    fputs("]}\n", f);
    return complete;
}

int main(int argc, char **argv)
{
    if (argc == 2 && strcmp(argv[1], "--help") == 0) { usage(stdout, argv[0]); return 0; }
    struct run r = {0};
    if (!arguments(argc, argv, &r.config)) { usage(stderr, argv[0]); return 2; }
    FILE *out = fopen(r.config.output, "wx");
    if (!out) { perror("open fresh output"); return 1; }
    pthread_condattr_t attr;
    if (pthread_mutex_init(&r.mutex, NULL) || pthread_condattr_init(&attr) ||
        pthread_condattr_setclock(&attr, CLOCK_MONOTONIC) || pthread_cond_init(&r.progress, &attr)) {
        fclose(out); return 1;
    }
    pthread_condattr_destroy(&attr);
    atomic_init(&r.phase, STARTING);
    for (int i = 0; i < STREAMS; ++i) r.streams[i].fd = -1;
    for (int i = 0; i < WORKERS; ++i)
        r.workers[i] = (struct worker){.run=&r, .index=i, .epoll=-1, .wake=-1, .cpu_start=-1, .cpu_end=-1};
    struct control ctrl = {.fd=-1};
    r.stage = "listeners";
    int control_fd = listen_on(r.config.bind, r.config.port + 1);
    int data_fd = control_fd >= 0 ? listen_on(r.config.bind, r.config.port) : -1;
    if (data_fd < 0) r.error = errno;
    else r.error = serve(&r, &ctrl, control_fd, data_fd);
    stop_workers(&r);
    if (data_fd >= 0) close(data_fd);
    if (control_fd >= 0) close(control_fd);
    char *bytes = NULL;
    size_t length = 0;
    FILE *buffer = open_memstream(&bytes, &length);
    bool complete = false, saved = false, delivered = false;
    if (buffer) {
        complete = report(buffer, &r);
        if (fclose(buffer) == 0) {
            saved = fwrite(bytes, 1, length, out) == length;
            if (r.final_requested)
                delivered = send_control(&ctrl, bytes, length, setup_deadline(&r)) == 0;
        }
    }
    if (fclose(out) != 0) saved = false;
    free(bytes);
    if (ctrl.fd >= 0) close(ctrl.fd);
    pthread_cond_destroy(&r.progress);
    pthread_mutex_destroy(&r.mutex);
    return complete && saved && delivered ? 0 : 1;
}

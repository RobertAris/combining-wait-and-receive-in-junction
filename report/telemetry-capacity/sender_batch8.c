#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "telemetry_send.h"

#include <endian.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <sched.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define NS_PER_SEC UINT64_C(1000000000)
#define BURST_NS_NUMERATOR (16 * NS_PER_SEC)
#define MAX_RAW_BYTES (256u * 1024u * 1024u)
#define MAX_HORIZON_NS (3600 * NS_PER_SEC)
#define SPIN_NS UINT64_C(50000)
#define MAX_WAIT_NS UINT64_C(10000000)
#define BATCH_RECORDS 8u
#define RECORD_BYTES 64u

enum row_status {
    ROW_FULL = 1,
    ROW_PARTIAL = 2,
    ROW_ATTEMPTED_ZERO = 3,
    ROW_FATAL = 4
};

struct row {
    uint64_t first_ns;
    uint64_t full_ns;
    uint64_t last_positive_ns;
    uint32_t bytes;
    uint32_t status;
};

_Static_assert(sizeof(struct row) == 32, "raw row must occupy 32 bytes");
_Static_assert(MAX_RAW_BYTES / sizeof(struct row) <=
               UINT64_MAX / BURST_NS_NUMERATOR, "arrival offset product fits");

struct stream {
    uint8_t batch[BATCH_RECORDS * RECORD_BYTES];
    /* k is the first row of the batch. sent is its accepted byte prefix. */
    size_t k;
    size_t length;
    size_t sent;
    uint64_t due_ns;
    uint32_t id;
    bool blocked;
};

struct failure {
    int error;
    const char *stage;
    size_t k;
};

static int fail(int error)
{
    errno = error;
    return -1;
}

static void remember_failure(struct failure *first, const char *stage, size_t k)
{
    if (first->error == 0)
        *first = (struct failure){errno, stage, k};
}

static void report_failure(uint32_t role, uint32_t shard, struct failure failure)
{
    if (failure.error == 0)
        return;
    if (failure.k == SIZE_MAX)
        fprintf(stderr, "telemetry role %u shard %u: %s (errno %d)\n",
                role, shard, failure.stage, failure.error);
    else
        fprintf(stderr, "telemetry role %u shard %u: %s at local k=%zu (errno %d)\n",
                role, shard, failure.stage, failure.k, failure.error);
}

static void put_word(uint8_t *dst, uint64_t word)
{
    word = htole64(word);
    memcpy(dst, &word, sizeof(word));
}

int telemetry_make_record(uint8_t dst[64], uint32_t stream, uint64_t seq,
                          uint64_t seed)
{
    if (dst == NULL || stream >= 64)
        return fail(EINVAL);
    put_word(dst, stream);
    put_word(dst + 8, seq);
    uint64_t common = seed ^ stream ^ (seq * UINT64_C(11400714819323198485));
    for (uint64_t j = 1; j <= 6; ++j)
        put_word(dst + 8 * (j + 1), common ^ (j * UINT64_C(6364136223846793005)));
    return 0;
}

static int raw_now(uint64_t *ns)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC_RAW, &ts) < 0)
        return -1;
    if ((uint64_t)ts.tv_sec > (UINT64_MAX - (uint64_t)ts.tv_nsec) / NS_PER_SEC)
        return fail(EOVERFLOW);
    *ns = (uint64_t)ts.tv_sec * NS_PER_SEC + (uint64_t)ts.tv_nsec;
    return 0;
}

static int validate_sockets(const int fds[4])
{
    struct stat sockets[4];
    for (unsigned j = 0; j < 4; ++j) {
        int type;
        socklen_t len = sizeof(type);
        if (getsockopt(fds[j], SOL_SOCKET, SO_TYPE, &type, &len) < 0)
            return -1;
        if (type != SOCK_STREAM)
            return fail(EPROTOTYPE);
        if (fstat(fds[j], &sockets[j]) < 0)
            return -1;
        for (unsigned i = 0; i < j; ++i) {
            if (sockets[i].st_ino == sockets[j].st_ino &&
                sockets[i].st_dev == sockets[j].st_dev)
                return fail(EINVAL);
        }
    }
    return 0;
}

static void schedule_batch(struct stream *stream, size_t count,
                           uint64_t epoch, uint64_t rate)
{
    size_t remaining = count / 4 - stream->k / 4;
    size_t records = remaining < BATCH_RECORDS ? remaining : BATCH_RECORDS;
    size_t last = stream->k + 4 * (records - 1);
    stream->length = records * RECORD_BYTES;
    stream->due_ns = epoch + BURST_NS_NUMERATOR * last / rate;
}

static size_t first_unfinished(const struct stream *stream)
{
    return stream->k + 4 * (stream->sent / RECORD_BYTES);
}

static int try_send(int fd, struct stream *stream, struct row *rows,
                    size_t count, uint64_t seed, uint64_t epoch, uint64_t rate,
                    uint64_t end, uint64_t *now, struct failure *first)
{
    bool first_attempt = rows[stream->k].first_ns == 0;
    size_t records = stream->length / RECORD_BYTES;
    if (first_attempt) {
        for (size_t i = 0; i < records; ++i)
            telemetry_make_record(stream->batch + i * RECORD_BYTES,
                                  stream->id, stream->k / 4 + i, seed);
    }
    if (raw_now(now) < 0)
        return -1;
    if (*now >= end)
        return 0;

    uint64_t attempt_ns = *now;
    ssize_t n = send(fd, stream->batch + stream->sent, stream->length - stream->sent,
                     MSG_DONTWAIT | MSG_NOSIGNAL);
    int clock_rc = n > 0 ? raw_now(now) : 0;
    if (first_attempt) {
        /* The initial call includes every row. Retries include only a suffix. */
        for (size_t i = 0; i < records; ++i) {
            struct row *row = &rows[stream->k + 4 * i];
            row->first_ns = htole64(attempt_ns);
            row->status = htole32(ROW_ATTEMPTED_ZERO);
        }
    }
    if (n > 0) {
        size_t accepted = stream->sent + (size_t)n;
        for (size_t i = stream->sent / RECORD_BYTES; i * RECORD_BYTES < accepted; ++i) {
            struct row *row = &rows[stream->k + 4 * i];
            size_t bytes = accepted - i * RECORD_BYTES;
            bool full = bytes >= RECORD_BYTES;
            row->bytes = htole32(full ? RECORD_BYTES : (uint32_t)bytes);
            row->status = htole32(full ? ROW_FULL : ROW_PARTIAL);
            if (clock_rc == 0) {
                row->last_positive_ns = htole64(*now);
                if (full)
                    row->full_ns = row->last_positive_ns;
            }
        }
        stream->sent = accepted;
        if (accepted == stream->length) {
            stream->sent = 0;
            stream->k += 4 * records;
            if (stream->k < count)
                schedule_batch(stream, count, epoch, rate);
        }
    } else if (n == 0 || errno == EAGAIN || errno == EWOULDBLOCK) {
        stream->blocked = true;
    } else if (errno != EINTR) {
        size_t k = first_unfinished(stream);
        rows[k].status = htole32(ROW_FATAL);
        remember_failure(first, "send", k);
        stream->k = count;
    }
    return clock_rc;
}

static int wait_streams(const int fds[4], struct stream streams[4],
                        bool blocked, uint64_t delay)
{
    struct timespec timeout = {0, (long)delay};
    if (!blocked)
        return nanosleep(&timeout, NULL);

    struct pollfd pollfds[4];
    for (unsigned j = 0; j < 4; ++j)
        pollfds[j] = (struct pollfd){streams[j].blocked ? fds[j] : -1, POLLOUT, 0};
    int rc = ppoll(pollfds, 4, &timeout, NULL);
    if (rc > 0) {
        for (unsigned j = 0; j < 4; ++j) {
            if (pollfds[j].revents != 0)
                streams[j].blocked = false;
        }
    }
    return rc;
}

static void run_phase(const int fds[4], struct stream streams[4], struct row *rows,
                      size_t count, uint64_t seed, uint64_t epoch, uint64_t rate,
                      uint64_t end, struct failure *first)
{
    uint64_t now;
    if (raw_now(&now) < 0)
        goto clock_error;
    if (now >= epoch) {
        errno = ETIMEDOUT;
        remember_failure(first, "setup missed epoch", SIZE_MAX);
        count = 0;
    }

    uint64_t last_poll = 0;
    while (now < end) {
        uint64_t next = end;
        bool blocked = false;
        bool pending = false;
        /* At most one attempt per socket per pass, preserving its FIFO. */
        for (unsigned j = 0; j < 4; ++j) {
            struct stream *s = &streams[j];
            if (s->k >= count)
                continue;
            if (!s->blocked && s->due_ns <= now &&
                try_send(fds[j], s, rows, count, seed, epoch, rate, end,
                         &now, first) < 0)
                goto clock_error;
            if (now >= end)
                break;
            if (s->k >= count)
                continue;
            pending = true;
            if (s->blocked)
                blocked = true;
            else if (s->due_ns < next)
                next = s->due_ns;
        }

        if (!pending)
            break;
        if (raw_now(&now) < 0)
            goto clock_error;
        if (now >= end)
            break;
        uint64_t delay = next > now ? next - now : 0;
        if (delay <= SPIN_NS) {
            /* Probe blocked sockets periodically even during continuous sends. */
            if (!blocked || now - last_poll < SPIN_NS)
                continue;
            delay = 0;
        } else {
            /* Wake ahead of the next RAW deadline and finish pacing on RAW. */
            delay -= SPIN_NS;
            if (delay > MAX_WAIT_NS)
                delay = MAX_WAIT_NS;
        }

        if (blocked)
            last_poll = now;
        if (wait_streams(fds, streams, blocked, delay) < 0 && errno != EINTR) {
            remember_failure(first, blocked ? "ppoll" : "nanosleep", SIZE_MAX);
            if (!blocked)
                return;
            count = 0;
        }
        if (raw_now(&now) < 0)
            goto clock_error;
    }

    for (unsigned j = 0; j < 4; ++j) {
        if (streams[j].k < count) {
            errno = ETIMEDOUT;
            remember_failure(first, "drain expired", first_unfinished(&streams[j]));
            break;
        }
    }
    return;

clock_error:
    remember_failure(first, "CLOCK_MONOTONIC_RAW", SIZE_MAX);
}

static void save_rows(int out, const struct row *rows, size_t bytes,
                      struct failure *failure)
{
    const uint8_t *data = (const uint8_t *)rows;
    while (bytes != 0) {
        ssize_t n = write(out, data, bytes);
        if (n < 0 && errno == EINTR)
            continue;
        if (n <= 0) {
            if (n == 0)
                errno = EIO;
            remember_failure(failure, "write raw output", SIZE_MAX);
            break;
        }
        data += n;
        bytes -= (size_t)n;
    }
    if (close(out) < 0)
        remember_failure(failure, "close raw output", SIZE_MAX);
}

int telemetry_send_shard(const int fds[4], uint32_t role, uint32_t shard,
                         uint64_t seed, uint64_t records_per_stream,
                         uint64_t aggregate_rate, uint64_t epoch_raw_ns,
                         uint64_t wall_ns, uint64_t drain_ns, int cpu,
                         const char *raw_path)
{
    if (fds == NULL || raw_path == NULL || *raw_path == '\0' ||
        role >= 2 || shard >= 8 || aggregate_rate == 0 || wall_ns == 0 ||
        cpu < -1 || cpu >= CPU_SETSIZE)
        return fail(EINVAL);
    if (epoch_raw_ns > UINT64_MAX - wall_ns ||
        drain_ns > UINT64_MAX - (epoch_raw_ns + wall_ns))
        return fail(EOVERFLOW);
    if (records_per_stream > MAX_RAW_BYTES / (4 * sizeof(struct row)))
        return fail(E2BIG);

    size_t count = (size_t)records_per_stream * 4;
    if (count != 0 && BURST_NS_NUMERATOR * (count - 1) / aggregate_rate >= wall_ns)
        return fail(EINVAL);
    uint64_t end = epoch_raw_ns + wall_ns + drain_ns;
    uint64_t now;
    if (raw_now(&now) < 0)
        return -1;
    if (epoch_raw_ns <= now)
        return fail(ETIMEDOUT);
    if (end - now > MAX_HORIZON_NS)
        return fail(E2BIG);
    if (validate_sockets(fds) < 0)
        return -1;

    cpu_set_t original;
    if (cpu != -1) {
        if (sched_getaffinity(0, sizeof(original), &original) < 0)
            return -1;
        if (!CPU_ISSET(cpu, &original))
            return fail(EINVAL);
        cpu_set_t target;
        CPU_ZERO(&target);
        CPU_SET(cpu, &target);
        if (sched_setaffinity(0, sizeof(target), &target) < 0)
            return -1;
    }

    struct failure first = {0};
    struct failure output = {0};
    size_t bytes = count * sizeof(struct row);
    size_t ready_bytes = 0;
    struct row *rows = NULL;
    int out = open(raw_path, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0444);
    if (out < 0) {
        remember_failure(&first, "create raw output", SIZE_MAX);
        goto cleanup;
    }

    if (bytes != 0) {
        long page = sysconf(_SC_PAGESIZE);
        if (page <= 0) {
            errno = EINVAL;
            remember_failure(&first, "get page size", SIZE_MAX);
            goto cleanup;
        }
        rows = mmap(NULL, bytes, PROT_READ | PROT_WRITE,
                    MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (rows == MAP_FAILED) {
            rows = NULL;
            remember_failure(&first, "allocate rows", SIZE_MAX);
            goto cleanup;
        }
        /* A write per zero-filled page faults in private storage on this CPU. */
        volatile uint8_t *pages = (volatile uint8_t *)rows;
        for (size_t i = 0; i < bytes; i += (size_t)page)
            pages[i] = 0;
        ready_bytes = bytes;
    }

    struct stream streams[4] = {0};
    for (unsigned j = 0; j < 4 && count != 0; ++j) {
        streams[j].k = j;
        streams[j].id = 32 * role + shard + 8 * j;
        schedule_batch(&streams[j], count, epoch_raw_ns, aggregate_rate);
    }
    run_phase(fds, streams, rows, count, seed, epoch_raw_ns, aggregate_rate,
              end, &first);

cleanup:
    if (out >= 0)
        save_rows(out, rows, ready_bytes, &output);
    if (rows != NULL)
        munmap(rows, bytes);
    struct failure affinity = {0};
    if (cpu != -1 && sched_setaffinity(0, sizeof(original), &original) < 0)
        remember_failure(&affinity, "restore CPU affinity", SIZE_MAX);

    report_failure(role, shard, first);
    report_failure(role, shard, output);
    report_failure(role, shard, affinity);
    if (first.error != 0)
        return fail(first.error);
    if (output.error != 0)
        return fail(output.error);
    if (affinity.error != 0)
        return fail(affinity.error);
    return 0;
}

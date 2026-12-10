#ifndef BENCHMARK_BATCH_DIAGNOSTICS_H
#define BENCHMARK_BATCH_DIAGNOSTICS_H

#include <errno.h>
#include <inttypes.h>
#include <stdbool.h>
#include <stdio.h>
#include <sys/types.h>

enum { BATCH_DIAGNOSTICS_MAX_RESULTS = 8 };

/* One diagnostic echo loop owns these counters, including during warmup. */
static struct {
    uint64_t wait_calls;
    uint64_t wait_eintr;
    uint64_t wait_other_errors;
    uint64_t explicit_recv_calls;
    uint64_t explicit_recv_eagain;
    uint64_t explicit_recv_eintr;
    uint64_t data_records;
    uint64_t zero_records;
    uint64_t error_records;
    uint64_t bytes;
    /* Bucket sizes are readiness items for epoll and delivered records for native. */
    uint64_t return_hist[BATCH_DIAGNOSTICS_MAX_RESULTS + 1];
} batch_diagnostics;

static inline void batch_diagnostics_count_wait(long count, bool interrupted)
{
    ++batch_diagnostics.wait_calls;
    if (interrupted)
        ++batch_diagnostics.wait_eintr;
    else if (count < 0)
        ++batch_diagnostics.wait_other_errors;
    else if (count <= BATCH_DIAGNOSTICS_MAX_RESULTS)
        ++batch_diagnostics.return_hist[count];
}

static inline void batch_diagnostics_count_record(int64_t length)
{
    if (length > 0) {
        ++batch_diagnostics.data_records;
        batch_diagnostics.bytes += (uint64_t)length;
    } else if (length == 0) {
        ++batch_diagnostics.zero_records;
    } else {
        ++batch_diagnostics.error_records;
    }
}

static inline int batch_diagnostics_epoll_wait(int fd, struct epoll_event *events,
                                               int maxevents, int timeout)
{
    int count = epoll_wait(fd, events, maxevents, timeout);
    batch_diagnostics_count_wait(count, count < 0 && errno == EINTR);
    return count;
}

static inline ssize_t batch_diagnostics_recv(int fd, void *buffer, size_t length,
                                             int flags)
{
    ssize_t received = recv(fd, buffer, length, flags);
    if (!(flags & MSG_DONTWAIT))
        return received;

    ++batch_diagnostics.explicit_recv_calls;
    if (received < 0) {
        int error = errno;
        if (error == EAGAIN || error == EWOULDBLOCK) {
            ++batch_diagnostics.explicit_recv_eagain;
            return received;
        }
        if (error == EINTR) {
            ++batch_diagnostics.explicit_recv_eintr;
            return received;
        }
    }
    batch_diagnostics_count_record(received);
    return received;
}

static inline long batch_diagnostics_junction_wait_recv(
    int fd, struct junction_wait_recv_result *results, size_t capacity,
    int64_t timeout_us)
{
    long count = junction_wait_recv(fd, results, capacity, timeout_us);
    batch_diagnostics_count_wait(count, count == -EINTR);

    size_t limit = capacity < BATCH_DIAGNOSTICS_MAX_RESULTS
                       ? capacity : BATCH_DIAGNOSTICS_MAX_RESULTS;
    for (size_t i = 0; i < limit && (long)i < count; ++i)
        batch_diagnostics_count_record(results[i].result);
    return count;
}

static inline bool batch_diagnostics_report(void)
{
    int written = fprintf(stderr,
        "BATCH_ACTIVITY {\"scope\":\"whole_echo_loop\","
        "\"wait_calls\":%" PRIu64 ",\"wait_eintr\":%" PRIu64 ","
        "\"wait_other_errors\":%" PRIu64 ",\"explicit_recv_calls\":%" PRIu64 ","
        "\"explicit_recv_eagain\":%" PRIu64 ",\"explicit_recv_eintr\":%" PRIu64 ","
        "\"data_records\":%" PRIu64 ",\"zero_records\":%" PRIu64 ","
        "\"error_records\":%" PRIu64 ",\"bytes\":%" PRIu64 ","
        "\"return_hist\":[%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64
        ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 ",%" PRIu64 "]}\n",
        batch_diagnostics.wait_calls, batch_diagnostics.wait_eintr,
        batch_diagnostics.wait_other_errors, batch_diagnostics.explicit_recv_calls,
        batch_diagnostics.explicit_recv_eagain, batch_diagnostics.explicit_recv_eintr,
        batch_diagnostics.data_records, batch_diagnostics.zero_records,
        batch_diagnostics.error_records, batch_diagnostics.bytes,
        batch_diagnostics.return_hist[0], batch_diagnostics.return_hist[1],
        batch_diagnostics.return_hist[2], batch_diagnostics.return_hist[3],
        batch_diagnostics.return_hist[4], batch_diagnostics.return_hist[5],
        batch_diagnostics.return_hist[6], batch_diagnostics.return_hist[7],
        batch_diagnostics.return_hist[8]);
    int flushed = fflush(stderr);
    return written >= 0 && flushed == 0;
}

#define epoll_wait(fd, events, maxevents, timeout) \
    batch_diagnostics_epoll_wait((fd), (events), (maxevents), (timeout))
#define recv(fd, buffer, length, flags) \
    batch_diagnostics_recv((fd), (buffer), (length), (flags))
#define junction_wait_recv(fd, results, capacity, timeout_us) \
    batch_diagnostics_junction_wait_recv((fd), (results), (capacity), (timeout_us))

#endif /* BENCHMARK_BATCH_DIAGNOSTICS_H */

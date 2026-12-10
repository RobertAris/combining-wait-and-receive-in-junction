#ifndef WAITRECV_SERVICE_CLOSE_HOLD_H
#define WAITRECV_SERVICE_CLOSE_HOLD_H

#include <errno.h>
#include <stdint.h>
#include <time.h>

#define CLOSE_HOLD_NS_PER_SECOND UINT64_C(1000000000)

static int close_hold_now_ns(uint64_t *ns)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0)
        return -1;

    const uint64_t seconds = (uint64_t)ts.tv_sec;
    const uint64_t nanoseconds = (uint64_t)ts.tv_nsec;
    if (seconds > (UINT64_MAX - nanoseconds) / CLOSE_HOLD_NS_PER_SECOND) {
        errno = EOVERFLOW;
        return -1;
    }
    *ns = seconds * CLOSE_HOLD_NS_PER_SECOND + nanoseconds;
    return 0;
}

/* Call after the run drains. The outputs record entry and readiness for cleanup. */
static int close_hold_wait(uint64_t scheduled_end_ns, unsigned hold_ms,
                           uint64_t *entered_ns, uint64_t *before_cleanup_ns)
{
    const uint64_t hold_ns = UINT64_C(50000000);
    if (!entered_ns || !before_cleanup_ns || (hold_ms != 0 && hold_ms != 50)) {
        errno = EINVAL;
        return -1;
    }
    if (hold_ms == 50 && scheduled_end_ns > UINT64_MAX - hold_ns) {
        errno = EOVERFLOW;
        return -1;
    }
    const uint64_t deadline_ns = hold_ms == 50 ? scheduled_end_ns + hold_ns : 0;

    uint64_t now_ns;
    if (close_hold_now_ns(&now_ns) != 0)
        return -1;
    *entered_ns = now_ns;
    if (now_ns >= deadline_ns)
        return close_hold_now_ns(before_cleanup_ns);

    do {
        uint64_t remaining_ns = deadline_ns - now_ns;
        /* Keep the relative interval representable with a 32-bit time_t. */
        const uint64_t max_sleep_ns = INT32_MAX * CLOSE_HOLD_NS_PER_SECOND;
        if (remaining_ns > max_sleep_ns)
            remaining_ns = max_sleep_ns;
        const struct timespec delay = {
            .tv_sec = (time_t)(remaining_ns / CLOSE_HOLD_NS_PER_SECOND),
            .tv_nsec = (long)(remaining_ns % CLOSE_HOLD_NS_PER_SECOND),
        };
        if (nanosleep(&delay, NULL) != 0 && errno != EINTR)
            return -1;
        /* Derive any retry from the same deadline and a fresh clock reading. */
        if (close_hold_now_ns(&now_ns) != 0)
            return -1;
    } while (now_ns < deadline_ns);

    *before_cleanup_ns = now_ns;
    return 0;
}

#endif

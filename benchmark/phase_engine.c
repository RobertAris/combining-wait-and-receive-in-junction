#ifndef WR_PHASE_SPARSE_POLL
#define WR_PHASE_SPARSE_POLL 0
#endif

#if WR_PHASE_SPARSE_POLL == 1 && defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE 1
#endif
#define _POSIX_C_SOURCE 200809L
#ifdef __APPLE__
#define _DARWIN_C_SOURCE 1
#endif

#include "phase_engine.h"

#include <errno.h>
#include <poll.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>

#define NS_PER_SECOND UINT64_C(1000000000)
#define NS_PER_MILLISECOND UINT64_C(1000000)

#ifndef WR_PHASE_SCHEDULED_POLL
#define WR_PHASE_SCHEDULED_POLL 0
#endif

#if WR_PHASE_SCHEDULED_POLL == 1 || WR_PHASE_SPARSE_POLL == 1
#define FULL_POLL_INTERVAL_NS (5 * NS_PER_MILLISECOND)
#endif
#if WR_PHASE_SCHEDULED_POLL == 1
#define ARRIVAL_SPIN_NS UINT64_C(50000)
#endif

enum {
    MAX_CONNECTIONS = 256,
    MAX_REQUESTS = 4000000,
    MAX_OUTSTANDING_BYTES = 1 << 20,
    ARRIVAL_BATCH = 256,
    SEND_BATCH = 16,
    SEND_RETRY_ALLOWANCE = 256,
    READ_BYTES = 64 << 10,
};

struct connection {
    uint32_t *indices;
    unsigned char *frames;
    uint32_t capacity, head, length;
    /* The first sent entries await echoes; the rest await sends. */
    uint32_t sent, send_attempts, received;
#if WR_PHASE_SPARSE_POLL == 1
    uint32_t pending_slot;
    bool read_pending;
#endif
};

struct phase {
    struct wr_row *rows;
    struct wr_phase_stats *stats;
    uint64_t first_id, deadline_ns, next_intended_ns;
    uint32_t registered, active, frame_size, rate, count;
    uint32_t next_arrival, outstanding;
    int32_t overload_connection;
    struct pollfd pollfds[MAX_CONNECTIONS];
    struct connection connections[MAX_CONNECTIONS];
#if WR_PHASE_SPARSE_POLL == 1
    uint32_t pending_count, pending_indices[MAX_CONNECTIONS];
#endif
};

static bool fail(struct phase *phase, int32_t index, enum wr_row_status status,
                 int error_number)
{
    struct wr_phase_stats *stats = phase->stats;
    if (stats->error_status == WR_UNSCHEDULED) {
        stats->error_connection = index;
        stats->error_status = status;
        stats->system_errno = error_number;
    }
    return false;
}

static bool read_clock(struct phase *phase, clockid_t clock, uint64_t *ns)
{
    struct timespec time;
    if (clock_gettime(clock, &time) < 0)
        return fail(phase, -1, WR_IO_ERROR, errno);
    if (time.tv_sec < 0 ||
        (uint64_t)time.tv_sec > (UINT64_MAX - (uint64_t)time.tv_nsec) / NS_PER_SECOND)
        return fail(phase, -1, WR_IO_ERROR, EOVERFLOW);
    *ns = (uint64_t)time.tv_sec * NS_PER_SECOND + (uint64_t)time.tv_nsec;
    return true;
}

static uint64_t arrival_offset(const struct phase *phase, uint32_t index)
{
    return index * NS_PER_SECOND / phase->rate;
}

static uint32_t ring_slot(const struct connection *conn, uint32_t offset)
{
    uint32_t slot = conn->head + offset;
    return slot < conn->capacity ? slot : slot - conn->capacity;
}

static bool send_frames(struct phase *phase, uint32_t index, unsigned max_attempts);
#if WR_PHASE_SPARSE_POLL == 1
static bool receive_echoes(struct phase *phase, uint32_t index, bool drained);
#endif

static bool release_arrivals(struct phase *phase, uint64_t *now, uint64_t until_ns)
{
    for (unsigned i = 0; i < ARRIVAL_BATCH && phase->next_arrival < phase->count; ++i) {
        if (*now < phase->next_intended_ns || *now >= until_ns)
            break;

        uint32_t row_index = phase->next_arrival++;
        struct wr_row *row = &phase->rows[row_index];
        uint32_t conn_index = row_index % phase->active;
        struct connection *conn = &phase->connections[conn_index];
        row->release_ns = *now;
        if (conn->length == conn->capacity) {
            row->status = WR_OVERLOAD;
            if (phase->overload_connection < 0)
                phase->overload_connection = (int32_t)conn_index;
        } else {
            conn->indices[ring_slot(conn, conn->length)] = row_index;
            ++conn->length;
            ++phase->outstanding;
            if (conn->length > phase->stats->high_water)
                phase->stats->high_water = conn->length;
            struct pollfd *pfd = &phase->pollfds[conn_index];
            pfd->events |= POLLOUT;
#if WR_PHASE_SPARSE_POLL == 1
            if (conn->length == 1) {
                conn->pending_slot = phase->pending_count;
                phase->pending_indices[phase->pending_count++] = conn_index;
            }
            /* Release the row now, but let pending reads or faults be checked
               against the bytes already sent before writing the new row. */
            if (conn->sent + 1 == conn->length &&
                !(pfd->revents & (POLLIN | POLLERR | POLLHUP | POLLNVAL)) &&
                !send_frames(phase, conn_index, 1))
                return false;
#endif
        }

        if (phase->next_arrival < phase->count) {
            phase->next_intended_ns = phase->stats->start_ns +
                                      arrival_offset(phase, phase->next_arrival);
        }
        if (!read_clock(phase, CLOCK_MONOTONIC, now))
            return false;
    }
    return true;
}

static void make_frame(unsigned char *frame, uint32_t size, uint64_t id)
{
    memset(frame + 8, (unsigned char)id, size - 8);
    for (unsigned i = 0; i < 8; ++i)
        frame[i] = (unsigned char)(id >> (56 - 8 * i));
}

static bool send_frames(struct phase *phase, uint32_t index, unsigned max_attempts)
{
    struct connection *conn = &phase->connections[index];
    struct pollfd *pfd = &phase->pollfds[index];
    uint32_t size = phase->frame_size;
    for (unsigned i = 0; i < max_attempts && conn->sent < conn->length; ++i) {
#if WR_PHASE_SPARSE_POLL == 1
        /* Validate queued bytes against the previously sent range. A fresh
           read is necessary even when an earlier readiness snapshot was empty. */
        if (!receive_echoes(phase, index, false))
            return false;
        if (conn->read_pending)
            return true;
#endif
        uint64_t now;
        if (!read_clock(phase, CLOCK_MONOTONIC, &now))
            return false;
        if (now >= phase->deadline_ns)
            break;

        uint32_t slot = ring_slot(conn, conn->sent);
        uint32_t row_index = conn->indices[slot];
        struct wr_row *row = &phase->rows[row_index];
        unsigned char *frame = conn->frames + (size_t)slot * size;
        if (conn->send_attempts++ == 0)
            make_frame(frame, size, phase->first_id + row_index);

        ssize_t sent = send(pfd->fd, frame + row->bytes_sent, size - row->bytes_sent,
                            MSG_DONTWAIT | MSG_NOSIGNAL);
        if (sent < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)
            return fail(phase, (int32_t)index, WR_IO_ERROR, errno);
        if (sent == 0)
            return fail(phase, (int32_t)index, WR_IO_ERROR, 0);
        if (sent > 0)
            row->bytes_sent += (uint32_t)sent;

        if (row->bytes_sent == size) {
            if (!read_clock(phase, CLOCK_MONOTONIC, &row->send_ns))
                return false;
            ++conn->sent;
            conn->send_attempts = 0;
        } else if (conn->send_attempts == size + SEND_RETRY_ALLOWANCE) {
            return fail(phase, (int32_t)index, WR_SEND_ATTEMPT_LIMIT, 0);
        }
        if (sent < 0)
            break;
    }
    if (conn->sent == conn->length)
        pfd->events = POLLIN;
    return true;
}

static bool receive_echoes(struct phase *phase, uint32_t index, bool drained)
{
    struct connection *conn = &phase->connections[index];
    const struct pollfd *pfd = &phase->pollfds[index];
    unsigned char buffer[READ_BYTES];
    ssize_t received;
#if WR_PHASE_SPARSE_POLL == 1
    conn->read_pending = true;
#endif
    for (;;) {
        received = recv(pfd->fd, buffer, sizeof(buffer), MSG_DONTWAIT);
        if (received >= 0)
            break;

        int error_number = errno;
        if (error_number == EAGAIN || error_number == EWOULDBLOCK) {
#if WR_PHASE_SPARSE_POLL == 1
            conn->read_pending = false;
#endif
            if (pfd->revents & POLLERR) {
                int pending_error = 0;
                socklen_t length = sizeof(pending_error);
                if (getsockopt(pfd->fd, SOL_SOCKET, SO_ERROR, &pending_error, &length) < 0)
                    return fail(phase, (int32_t)index, WR_IO_ERROR, errno);
                if (pending_error)
                    return fail(phase, (int32_t)index, WR_IO_ERROR, pending_error);
            }
            return true;
        }
        if (error_number != EINTR)
            return fail(phase, (int32_t)index, WR_IO_ERROR, error_number);
        if (!drained)
            return true;

        /* The final nonblocking probe has no subsequent receive pass. */
        uint64_t now;
        if (!read_clock(phase, CLOCK_MONOTONIC, &now))
            return false;
        if (now >= phase->deadline_ns)
            return fail(phase, (int32_t)index, WR_TIMEOUT, 0);
    }

    uint64_t received_ns = 0;
    if (!drained) {
        if (!read_clock(phase, CLOCK_MONOTONIC, &received_ns))
            return false;
        if (received_ns >= phase->deadline_ns)
            return fail(phase, (int32_t)index, WR_TIMEOUT, 0);
    }
    if (received == 0)
        return fail(phase, (int32_t)index, WR_EOF, 0);

    uint32_t size = phase->frame_size;
    for (size_t offset = 0; offset < (size_t)received;) {
#if WR_PHASE_SPARSE_POLL == 1
        if (conn->length == 0)
#else
        if (conn->sent == 0)
#endif
            return fail(phase, (int32_t)index, WR_UNEXPECTED_DATA, 0);

        struct wr_row *row = &phase->rows[conn->indices[conn->head]];
        const unsigned char *frame = conn->frames + (size_t)conn->head * size;
        size_t length = size - conn->received;
#if WR_PHASE_SPARSE_POLL == 1
        /* A peer can echo a short write before the rest of the frame is sent. */
        if (conn->sent == 0) {
            if (conn->received >= row->bytes_sent)
                return fail(phase, (int32_t)index, WR_UNEXPECTED_DATA, 0);
            length = row->bytes_sent - conn->received;
        }
#endif
        if (length > (size_t)received - offset)
            length = (size_t)received - offset;
        if (memcmp(buffer + offset, frame + conn->received, length) != 0) {
            row->status = WR_CORRUPT;
            return fail(phase, (int32_t)index, WR_CORRUPT, 0);
        }
        offset += length;
        conn->received += (uint32_t)length;
        if (conn->received == size) {
            row->complete_ns = received_ns;
            row->status = WR_OK;
            conn->head = ring_slot(conn, 1);
            --conn->sent;
            --conn->length;
            --phase->outstanding;
            conn->received = 0;
#if WR_PHASE_SPARSE_POLL == 1
            if (conn->length == 0) {
                uint32_t last = phase->pending_indices[--phase->pending_count];
                phase->pending_indices[conn->pending_slot] = last;
                phase->connections[last].pending_slot = conn->pending_slot;
            }
#endif
        }
    }
    return true;
}

#if WR_PHASE_SPARSE_POLL == 1
static bool wait_sparse(struct phase *phase, struct pollfd *fds, nfds_t width,
                        uint64_t wake_ns, int *ready)
{
#ifdef __linux__
    /* Take already available readiness without arming a timer. When none
       is available, ppoll preserves the submillisecond arrival spacing. */
    *ready = poll(fds, width, 0);
    if (*ready != 0)
        return true;
#endif
    uint64_t now;
    if (!read_clock(phase, CLOCK_MONOTONIC, &now))
        return false;
    uint64_t wait_ns = now < wake_ns ? wake_ns - now : 0;
#ifdef __linux__
    if (wait_ns != 0) {
        const struct timespec timeout = {.tv_nsec = (long)wait_ns};
        *ready = ppoll(fds, width, &timeout, NULL);
    }
#else
    *ready = poll(fds, width, (int)((wait_ns + NS_PER_MILLISECOND - 1) /
                                   NS_PER_MILLISECOND));
#endif
    return true;
}

static bool run_phase(struct phase *phase)
{
    struct pollfd compact[MAX_CONNECTIONS];
    uint32_t indices[MAX_CONNECTIONS];
    uint64_t full_interval_ns = FULL_POLL_INTERVAL_NS;
#ifndef __linux__
    /* Reserve one millisecond for poll's rounded-up timeout. */
    full_interval_ns -= NS_PER_MILLISECOND;
#endif
    uint64_t next_full_poll_ns = 0;
    uint32_t full_start = 0;
    for (;;) {
        uint64_t now;
        if (!read_clock(phase, CLOCK_MONOTONIC, &now))
            return false;
        bool drained = phase->next_arrival == phase->count && phase->outstanding == 0;
        if (!drained && now >= phase->deadline_ns)
            return fail(phase, -1, WR_TIMEOUT, 0);

        bool full_poll = drained || now >= next_full_poll_ns;
        uint32_t width;
        int ready;
        if (full_poll) {
            struct pollfd *registered = phase->pollfds;
            width = phase->registered;
            ready = poll(registered, (nfds_t)width, 0);
            if (ready >= 0 && !drained) {
                uint64_t remaining = phase->deadline_ns - now;
                next_full_poll_ns = now + (remaining < full_interval_ns
                                           ? remaining : full_interval_ns);
            }
        } else {
            if (!release_arrivals(phase, &now, next_full_poll_ns))
                return false;
            if (now >= next_full_poll_ns || phase->pending_count == 0)
                continue;

            /* Arrivals and receives below can change the pending list. Keep
               the mapping from this poll fixed until its events are serviced. */
            width = phase->pending_count;
            for (uint32_t i = 0; i < width; ++i) {
                indices[i] = phase->pending_indices[i];
                compact[i] = phase->pollfds[indices[i]];
            }
            uint64_t wake_ns = next_full_poll_ns;
            if (phase->next_arrival < phase->count && phase->next_intended_ns < wake_ns)
                wake_ns = phase->next_intended_ns;
            if (!wait_sparse(phase, compact, (nfds_t)width, wake_ns, &ready))
                return false;
            if (ready > 0) {
                for (uint32_t i = 0; i < width; ++i)
                    phase->pollfds[indices[i]].revents = compact[i].revents;
            }
        }
        if (ready < 0) {
            if (errno != EINTR)
                return fail(phase, -1, WR_IO_ERROR, errno);
            if (drained && now >= phase->deadline_ns)
                return fail(phase, -1, WR_TIMEOUT, 0);
            continue;
        }

        bool serviced = false;
        uint32_t slot = full_poll ? full_start : 0;
        for (uint32_t checked = 0; ready > 0 && checked < width; ++checked) {
            uint32_t index = full_poll ? slot : indices[slot];
            if (++slot == width)
                slot = 0;
            struct pollfd *pfd = &phase->pollfds[index];
            short events = pfd->revents;
            if (events == 0)
                continue;

            bool check_only = phase->next_arrival == phase->count && phase->outstanding == 0;
            if (!check_only) {
                if (!read_clock(phase, CLOCK_MONOTONIC, &now))
                    return false;
                if (now >= phase->deadline_ns)
                    return fail(phase, -1, WR_TIMEOUT, 0);
                /* Refresh level-triggered events when the next full scan is due.
                   Rotate full scans so a long ready batch cannot starve its tail. */
                if (serviced && now >= next_full_poll_ns)
                    break;
                if (serviced && !release_arrivals(phase, &now, next_full_poll_ns))
                    return false;
                if (now >= phase->deadline_ns)
                    return fail(phase, -1, WR_TIMEOUT, 0);
            }
            if (events & POLLNVAL)
                return fail(phase, (int32_t)index, WR_IO_ERROR, EBADF);
            struct connection *conn = &phase->connections[index];
            if (events & (POLLIN | POLLERR | POLLHUP)) {
                if (!receive_echoes(phase, index, check_only))
                    return false;
            } else {
                /* This poll no longer reports pending input. */
                conn->read_pending = false;
            }
            if ((pfd->events & POLLOUT) && !(events & (POLLERR | POLLHUP)) &&
                ((events & POLLOUT) || conn->send_attempts == 0)) {
                unsigned attempts = (events & POLLOUT) ? SEND_BATCH : 1;
                if (!send_frames(phase, index, attempts))
                    return false;
            }

            pfd->revents = 0;
            --ready;
            serviced = true;
            if (full_poll)
                full_start = slot;
        }
        if (drained)
            return true;
    }
}
#else
static bool run_phase(struct phase *phase)
{
#if WR_PHASE_SCHEDULED_POLL == 1
    bool polled_all = false;
    uint64_t last_full_poll_ns = 0;
#endif
    for (;;) {
        uint64_t now;
        if (!read_clock(phase, CLOCK_MONOTONIC, &now))
            return false;
#if WR_PHASE_SCHEDULED_POLL == 1
        if (polled_all && phase->outstanding == 0 && phase->next_arrival < phase->count &&
            now < phase->next_intended_ns && phase->next_intended_ns - now <= ARRIVAL_SPIN_NS) {
            /* Wait for one imminent release, then service any due scan below. */
            do {
                if (!read_clock(phase, CLOCK_MONOTONIC, &now))
                    return false;
            } while (now < phase->next_intended_ns);
        }
#endif
        if (!release_arrivals(phase, &now, phase->deadline_ns))
            return false;

        bool arrivals_done = phase->next_arrival == phase->count;
        bool drained = arrivals_done && phase->outstanding == 0;
        int timeout_ms = 0;
        if (!drained) {
            if (now >= phase->deadline_ns)
                return fail(phase, -1, WR_TIMEOUT, 0);
            if (arrivals_done) {
                uint64_t wait_ns = phase->deadline_ns - now;
                if (wait_ns > NS_PER_SECOND)
                    wait_ns = NS_PER_SECOND;
                timeout_ms = (int)((wait_ns + NS_PER_MILLISECOND - 1) /
                                   NS_PER_MILLISECOND);
            }
        }

        /* The final zero-time poll also checks idle sockets for queued faults. */
        uint32_t poll_width = phase->registered;
#if WR_PHASE_SCHEDULED_POLL == 1
        if (!arrivals_done && polled_all && now >= last_full_poll_ns &&
            now - last_full_poll_ns < FULL_POLL_INTERVAL_NS)
            poll_width = phase->active;
#endif
        int ready = poll(phase->pollfds, (nfds_t)poll_width, timeout_ms);
        if (ready < 0) {
            if (errno != EINTR)
                return fail(phase, -1, WR_IO_ERROR, errno);
            if (drained && now >= phase->deadline_ns)
                return fail(phase, -1, WR_TIMEOUT, 0);
            continue;
        }
#if WR_PHASE_SCHEDULED_POLL == 1
        if (poll_width == phase->registered) {
            /* Use the pre-poll sample only after a completed full scan. */
            last_full_poll_ns = now;
            polled_all = true;
        }
#endif
        for (uint32_t i = 0; ready > 0 && i < poll_width; ++i) {
            short events = phase->pollfds[i].revents;
            if (events == 0)
                continue;
            --ready;

            bool check_only = arrivals_done && phase->outstanding == 0;
            if (!check_only) {
                if (!read_clock(phase, CLOCK_MONOTONIC, &now))
                    return false;
                if (now >= phase->deadline_ns)
                    return fail(phase, -1, WR_TIMEOUT, 0);
            }
            if (events & POLLNVAL)
                return fail(phase, (int32_t)i, WR_IO_ERROR, EBADF);
            if ((events & (POLLIN | POLLERR | POLLHUP)) && !receive_echoes(phase, i, check_only))
                return false;
            if ((events & POLLOUT) && !(events & (POLLERR | POLLHUP)) &&
                !send_frames(phase, i, SEND_BATCH))
                return false;
        }
        if (drained)
            return true;
    }
}
#endif

static void mark_outstanding(const struct phase *phase)
{
    int32_t error_connection = phase->stats->error_connection;
    for (uint32_t i = 0; i < phase->active; ++i) {
        const struct connection *conn = &phase->connections[i];
        uint32_t status = (uint32_t)phase->stats->error_status;
        /* The mismatched row is already marked. Its neighbors were aborted. */
        if ((error_connection >= 0 && (uint32_t)error_connection != i) || status == WR_CORRUPT)
            status = WR_ABORTED;
        for (uint32_t j = 0; j < conn->length; ++j) {
            struct wr_row *row = &phase->rows[conn->indices[ring_slot(conn, j)]];
            if (row->status == WR_UNSCHEDULED)
                row->status = status;
        }
    }
}

static void run_timed(struct phase *phase, uint64_t drain_ns)
{
    struct wr_phase_stats *stats = phase->stats;
    uint64_t duration_ns = arrival_offset(phase, phase->count - 1) + drain_ns;
    uint64_t cpu_start, cpu_end, end;
    if (!read_clock(phase, CLOCK_MONOTONIC, &stats->start_ns))
        return;
    if (stats->start_ns > UINT64_MAX - duration_ns) {
        fail(phase, -1, WR_IO_ERROR, EOVERFLOW);
        return;
    }
    phase->deadline_ns = stats->start_ns + duration_ns;
    phase->next_intended_ns = stats->start_ns;
    if (!read_clock(phase, CLOCK_THREAD_CPUTIME_ID, &cpu_start))
        return;

    bool ok = run_phase(phase);
    if (read_clock(phase, CLOCK_THREAD_CPUTIME_ID, &cpu_end))
        stats->thread_cpu_ns = cpu_end - cpu_start;
    else
        ok = false;
    if (read_clock(phase, CLOCK_MONOTONIC, &end))
        stats->elapsed_ns = end - stats->start_ns;
    else
        ok = false;

    if (!ok)
        mark_outstanding(phase);
    else if (phase->overload_connection >= 0)
        fail(phase, phase->overload_connection, WR_OVERLOAD, 0);
}

int wr_run_phase(const int *fds, uint32_t registered, uint32_t active,
                 uint32_t frame_size, uint32_t rate, uint64_t first_id,
                 uint32_t count, uint64_t drain_ns, struct wr_row *rows,
                 struct wr_phase_stats *stats)
{
    if (!fds || !stats || (count && !rows) ||
        registered == 0 || registered > MAX_CONNECTIONS || active == 0 || active > registered ||
        (frame_size != 64 && frame_size != 4096) || rate == 0 || rate > NS_PER_SECOND ||
        count > MAX_REQUESTS || first_id > UINT64_MAX - count ||
        drain_ns == 0 || drain_ns > 3600 * NS_PER_SECOND)
        return -1;
    for (uint32_t i = 0; i < registered; ++i) {
        if (fds[i] < 0)
            return -1;
    }

    *stats = (struct wr_phase_stats){.error_connection = -1};
    if (count == 0)
        return 0;

    struct phase phase = {
        .rows = rows, .stats = stats, .first_id = first_id,
        .registered = registered, .active = active, .frame_size = frame_size,
        .rate = rate, .count = count, .overload_connection = -1,
    };
    for (uint32_t i = 0; i < registered; ++i)
        phase.pollfds[i] = (struct pollfd){.fd = fds[i], .events = POLLIN};

    /* Each active ring holds at most its share of arrivals and 1 MiB of frames.
       Frame bytes are generated on the first send attempt for a slot. */
    uint32_t limit = MAX_OUTSTANDING_BYTES / frame_size;
    size_t slots = 0;
    for (uint32_t i = 0; i < active; ++i) {
        uint32_t assigned = count / active + (i < count % active);
        uint32_t capacity = assigned < limit ? assigned : limit;
        phase.connections[i].capacity = capacity;
        slots += capacity;
    }
    uint32_t *indices = malloc(slots * sizeof(*indices));
    unsigned char *frames = NULL;
    if (indices)
        frames = malloc(slots * frame_size);
    if (!frames) {
        fail(&phase, -1, WR_IO_ERROR, ENOMEM);
    } else {
        size_t offset = 0;
        for (uint32_t i = 0; i < active; ++i) {
            struct connection *conn = &phase.connections[i];
            conn->indices = indices + offset;
            conn->frames = frames + offset * frame_size;
            offset += conn->capacity;
        }
        run_timed(&phase, drain_ns);
    }
    free(frames);
    free(indices);
    return stats->error_status != WR_UNSCHEDULED;
}

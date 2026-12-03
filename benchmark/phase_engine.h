#ifndef JUNCTION_BENCH_PHASE_ENGINE_H
#define JUNCTION_BENCH_PHASE_ENGINE_H

#include <stdint.h>

/* Local client-side interface. All sockets are connected and nonblocking.
 * The caller owns the ordered fd array and zeroed output storage. */
enum wr_row_status {
    WR_UNSCHEDULED, WR_OK, WR_OVERLOAD, WR_TIMEOUT, WR_CORRUPT,
    WR_EOF, WR_UNEXPECTED_DATA, WR_IO_ERROR, WR_ABORTED, WR_SEND_ATTEMPT_LIMIT
};
struct wr_row {
    uint64_t release_ns, send_ns, complete_ns;
    uint32_t bytes_sent, status;
};
struct wr_phase_stats {
    uint64_t start_ns, elapsed_ns, thread_cpu_ns;
    uint32_t high_water;
    int32_t error_connection, error_status, system_errno;
};

/* Returns zero iff every intended row was validated, positive on a failed phase,
 * or -1 on invalid arguments. A zero-length warm-up is valid. The integer
 * rate, first global request ID and per-phase index define each intended row.
 * Relative offsets use floor(i * 1e9 / rate). Reuse requires a fully drained
 * successful preceding phase. No fd ownership transfers to this function. */
int wr_run_phase(const int *fds, uint32_t registered, uint32_t active,
                 uint32_t frame_size, uint32_t rate, uint64_t first_id,
                 uint32_t count, uint64_t drain_ns, struct wr_row *rows,
                 struct wr_phase_stats *stats);
#endif

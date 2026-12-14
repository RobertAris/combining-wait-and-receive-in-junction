#ifndef TELEMETRY_SEND_H
#define TELEMETRY_SEND_H

#include <stdint.h>

int telemetry_make_record(uint8_t dst[64], uint32_t stream, uint64_t seq,
                          uint64_t seed);

/*
 * Send one Linux shard for role 0 or 1 and shard 0 through 7.
 * fds holds four distinct, caller-owned connected stream sockets in wire order.
 * The calling thread is pinned to cpu for the phase, with -1 leaving affinity
 * alone. The original affinity is restored before return.
 *
 * The caller provides a future CLOCK_MONOTONIC_RAW epoch including any role
 * offset. The last intended arrival must precede epoch + wall_ns. Drain ends
 * at epoch + wall_ns + drain_ns, at most one hour from entry. The output limit
 * is 256 MiB per call.
 *
 * raw_path is created exclusively. Each 32-byte little-endian row in intended
 * local arrival order contains first-attempt, full-write and last-positive-write
 * ns (uint64_t each), then bytes accepted and status (uint32_t each). Missing
 * times are zero. Statuses are 0 unattempted, 1 full, 2 partial, 3 attempted
 * with no bytes accepted and 4 fatal socket error.
 *
 * Both functions return 0 or -1 with errno. A shard with unfinished rows at
 * the drain deadline reports ETIMEDOUT unless an earlier error occurred.
 * Runtime failures preserve the rows and report the first error on stderr.
 */
int telemetry_send_shard(const int fds[4], uint32_t role, uint32_t shard,
                         uint64_t seed, uint64_t records_per_stream,
                         uint64_t aggregate_rate, uint64_t epoch_raw_ns,
                         uint64_t wall_ns, uint64_t drain_ns, int cpu,
                         const char *raw_path);

#endif

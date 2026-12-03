// wait_recv.h - experimental native Junction receive-set interface.
#pragma once

#include <stddef.h>
#include <stdint.h>

// Private prototype ABI, not Linux system-call numbers. These must agree with
// the Junction binary loading the application. There is no Linux fallback or
// runtime discovery: calling the native functions outside Junction is invalid.
enum {
  JUNCTION_WAIT_RECV_CREATE = 0,
  JUNCTION_WAIT_RECV_ADD = 1,
  JUNCTION_WAIT_RECV_REMOVE = 2,
  JUNCTION_WAIT_RECV_WAIT = 3,
  JUNCTION_WAIT_RECV_BORROW = 5,
  JUNCTION_WAIT_RECV_RELEASE = 6,
  JUNCTION_WAIT_RECV_MAX_RESULTS = 8,
  JUNCTION_WAIT_RECV_DISPATCH_SLOT = 511,
  JUNCTION_WAIT_RECV_GATEWAY_SLOT = 453
};

struct junction_wait_recv_result {
  uint64_t user_data;
  // Positive: copied bytes. Zero: EOF. Negative: Linux errno for this socket.
  int64_t result;
};

struct junction_wait_recv_span {
  uint64_t user_data;
  // Positive: payload bytes. Zero: EOF. Negative: Linux errno for this socket.
  int64_t result;
  // EOF and errors have null data and zero backing_bytes.
  const void *data;
  uint64_t backing_bytes;
};

// All calls on a set, including closing it, belong to its creating thread.
// Buffers remain valid and unchanged in address/capacity until removal. Remove
// a socket before closing it. A socket has one reader; concurrent recv is not
// supported. Copied data is owned by the caller and needs no release call.
//
// Each call returns a nonnegative value on success or a negative Linux errno;
// errno is not modified. create returns a set fd (destroy with ordinary close),
// add/remove return zero, and wait returns the number of result records.
// timeout_us: -1 means infinite, 0 means poll, positive means a relative timeout.
// wait never waits to fill a batch and returns at most one record per socket.
// EOF/errors are reported once; the registration is then silent until removed.
// Buffers for different registrations must not overlap, and the output record
// array must not overlap any receive buffer. Do not access buffers during wait.
// Register only connected TCP sockets. Fork/exec/snapshot and cross-thread
// close/reconfiguration of an active set are outside this prototype's contract.

// Borrow has the same timeout and record count rules as wait. It leaves the
// registered buffers untouched and caps payload at 32768 bytes per batch and
// min(set byte budget, registered buffer capacity) per socket.
// For a positive result, data points to result readable bytes. backing_bytes
// reports the size of the backing storage. The trusted guest must treat the
// span as read-only and stop using it when the batch is released or the set is
// closed. Keep the output array separate from registered buffers and spans.
// Only a batch with data needs release. While it is outstanding, wait, borrow,
// add and remove return -EBUSY. Release returns zero on success or -ENOENT if
// no batch is outstanding. Closing the set also releases the batch.

#if defined(__linux__) && defined(__x86_64__)

#if defined(__cplusplus)
static_assert(sizeof(long) == 8 && sizeof(void *) == 8);
static_assert(sizeof(struct junction_wait_recv_result) == 16);
#else
_Static_assert(sizeof(long) == 8 && sizeof(void *) == 8, "LP64 ABI required");
_Static_assert(sizeof(struct junction_wait_recv_result) == 16,
               "wait_recv result ABI must be 16 bytes");
#endif

static inline long junction_wait_recv_call(long op, long a1, long a2, long a3,
                                           long a4, long a5) {
  // Reuse the existing context gateway: it saves the entry frame, marks the
  // thread in-kernel and handles signals on return. Junction rewires slot 453
  // to its stack-switching entry when that mode is enabled.
  typedef long (*entry_fn)(long, long, long, long, long, long, long);
  const entry_fn *table = (const entry_fn *)(uintptr_t)0x200000UL;
  return table[JUNCTION_WAIT_RECV_GATEWAY_SLOT](
      op, a1, a2, a3, a4, a5, JUNCTION_WAIT_RECV_DISPATCH_SLOT);
}

static inline long junction_wait_recv_create(size_t byte_budget) {
  return junction_wait_recv_call(JUNCTION_WAIT_RECV_CREATE, (long)byte_budget,
                                  0, 0, 0, 0);
}

static inline long junction_wait_recv_add(int setfd, int sockfd, void *buffer,
                                          size_t capacity,
                                          uint64_t user_data) {
  return junction_wait_recv_call(JUNCTION_WAIT_RECV_ADD, setfd, sockfd,
                                  (long)(uintptr_t)buffer, (long)capacity,
                                  (long)user_data);
}

static inline long junction_wait_recv_remove(int setfd, int sockfd) {
  return junction_wait_recv_call(JUNCTION_WAIT_RECV_REMOVE, setfd, sockfd, 0,
                                  0, 0);
}

static inline long junction_wait_recv(int setfd,
                                      struct junction_wait_recv_result *results,
                                      size_t max_results, int64_t timeout_us) {
  return junction_wait_recv_call(JUNCTION_WAIT_RECV_WAIT, setfd,
                                  (long)(uintptr_t)results, (long)max_results,
                                  (long)timeout_us, 0);
}

static inline long junction_wait_recv_borrow(
    int setfd, struct junction_wait_recv_span *out, size_t max_results,
    int64_t timeout_us) {
  return junction_wait_recv_call(JUNCTION_WAIT_RECV_BORROW, setfd,
                                 (long)(uintptr_t)out, (long)max_results,
                                 (long)timeout_us, 0);
}

static inline long junction_wait_recv_release(int setfd) {
  return junction_wait_recv_call(JUNCTION_WAIT_RECV_RELEASE, setfd, 0, 0, 0, 0);
}

#endif  // Linux x86_64 native calls.

#if defined(__cplusplus)
// LibOS backend reached only after the context gateway. Applications should use
// the inline interface above rather than linking this backend directly.
extern "C" int64_t junction_wait_recv_dispatch(int64_t op, int64_t a1,
                                              int64_t a2, int64_t a3,
                                              int64_t a4, int64_t a5);
#endif

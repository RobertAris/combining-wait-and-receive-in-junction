# Copied-buffer wait_recv prototype

First prototype **2026-11-03**. Linux admission revision **2026-12-01**.
Base `306b7d1b428b884c5b5bfe0461459e0570800eea`.

## Implementation and status

The implementation is in the separate `wait-recv-v1` branch/worktree at
`worktrees/junction-wait-recv`. The baseline checkout in `vendor/junction` is
unchanged. The complete source change is preserved as
[a patch](../patches/junction/wait-recv-v1.patch) with
[file hashes](../patches/junction/wait-recv-v1.json); no commit or push was made.

The LibOS backend builds on Ubuntu 24.04.5 x86_64. With the revised admission
guard, 13 TCP tests passed in both normal and stack-switching mode on TAP.
One guest reset-injection case skipped in each suite. The guest acknowledged receipt of one byte before an external Linux peer reset the connection. In both entry modes, the next wait returned one ECONNRESET record and the following wait timed out. The ten shared queue/deadline tests also pass with macOS sanitizers.
[Linux evidence](../handoff/tasks/2026-12-01-morning.md) and
[original portable checks](../artifacts/wait-recv-v1/local-validation.json).

## Application interface

Include `junction/net/wait_recv.h` in a Linux x86_64 application running inside
the patched Junction. The header has no runtime library/preload dependency.
Calling its native functions in an ordinary Linux process is invalid: there is
no emulated fallback or runtime ABI discovery in v1.

```c
long setfd = junction_wait_recv_create(4096);  /* per-socket byte budget */
/* Check every return: negative values are Linux errno, not POSIX -1/errno. */
long rc = junction_wait_recv_add(setfd, connected_fd, buffer, capacity, cookie);
struct junction_wait_recv_result records[8];
long n = junction_wait_recv(setfd, records, 8, 1000); /* timeout in us */
/* records[i].user_data identifies the registered connection.
 * records[i].result > 0: bytes now in its buffer; 0: EOF; < 0: socket error.
 * Consume those bytes before the next wait call. Handle partial TCP frames. */
rc = junction_wait_recv_remove(setfd, connected_fd);
/* Only after successful removal: close(connected_fd). Finally close(setfd). */
```

All operations and close belong to the creating Junction thread/process. A
registered socket has one reader. This is checked within a set (including fd
aliases); global ownership across other sets/readers is a caller contract.
The caller must confirm a successful TCP handshake. On 2026-12-01 the
registration guard was revised to reject a definite pending connection with
`-ENOTCONN`. The earlier guard admitted a pending nonblocking dial. After
completion, the same fd now registers successfully. Caladan can return an
accepted fd before the final ACK. Applications can confirm completion with
writability and zero `SO_ERROR` or a completed application-level handshake.
Caladan exposes the same reset status for a failed dial and some formerly
established connections. The guard permits terminal status so established
sockets can still deliver data, EOF and errors. [Original finding](../handoff/tasks/2026-11-09-readiness.md)
and [Linux regression](../artifacts/cloudlab-2026-12-01/morning/evidence/admission/default.log).
Buffers must remain valid until removal,
different registrations may not overlap, and result storage must not overlap
receive buffers. Arbitrary invalid pointers do not have Linux-style EFAULT
recovery. Fork, snapshots, and cross-thread close/reconfiguration are outside v1.
The set fd is initially close-on-exec.

`max_results` is 1-8. Timeout is `-1` for infinite, `0` for polling, or positive
microseconds. A call returns as soon as it has useful records and no immediately
available unserved work; it does not wait to fill a batch. Each socket produces
at most one record per call. EOF/errors produce one terminal record and silence
that registration until removal; reusing it requires removal and a new add.
Call-level interruption returns `-EINTR`; already produced records take priority.

## Native mechanism

- A dedicated wait-set fd retains socket references at registration, attaches
  directly to `PollSource`, and maintains an allocation-free intrusive ready
  queue. There is no `epoll_wait` call or epoll-event array in the native path.
- Receive pops a registration, releases the queue lock, and invokes existing
  `TCPSocket::ReadFrom(..., nonblocking=true)` with the byte/buffer cap.
- Notifications take PollSource lock then queue lock. Attach, detach, and receive
  never run under queue lock. Unregister detaches before freeing the registration.
- Completed nodes are deferred until batch return; unserved nodes retain FIFO
  priority. Notification generations preserve data arrivals racing stale reads.
- One absolute microsecond deadline survives stale readiness. Its timer records
  expiration even while receive is running; timer cancellation happens outside
  queue-lock scopes.
- Public calls use Junction's existing context gateway at slot 453. A private
  multiplexed slot 511 dispatches create/add/remove/wait after proper syscall
  context entry. The table ends at the existing VDSO page boundary, guarded by a
  static assertion. This is an experimental private ABI, not a Linux syscall.

## Recreate and validate

For source reconstruction before dependency installation, apply to an explicit
clean source destination (the baseline is preserved):

```sh
bash scripts/apply-wait-recv.sh /path/to/junction-wait-recv
```

For the first Linux build, follow the [separate native build sequence](build.md#separate-native-build-sequence-reviewed-2026-11-09-not-executed):
guarded dependency installation in a pristine second checkout, then direct
checksum-verified patch application. The reconstruction helper above rejects
installed submodule patches; it is not the post-install patch step.

The [baseline build helper](../scripts/build-junction.sh) intentionally refuses
modified source. For this variant, use the same dependency/toolchain settings
and upstream `scripts/build.sh` in the patched checkout; collect before/after
state with `scripts/record-build.py`, retain command/exit logs, and identify the
patch hash alongside the base revision. Do not disable the baseline guard or
report the variant as an unmodified upstream build.

Local core test (from the artifact repository root):

```sh
clang++ -std=c++20 -Wall -Wextra -Werror -pedantic \
  -fsanitize=address,undefined -fno-omit-frame-pointer \
  -I worktrees/junction-wait-recv \
  worktrees/junction-wait-recv/junction/net/wait_recv_core_test.cc \
  -o /tmp/junction-wait-recv-core-test
/tmp/junction-wait-recv-core-test
```

List tests with CTest directly. The real native test is
registered only in Junction, not as an ordinary Linux test. With runtime setup
and scheduler already established, run `wait_recv_test_junction`; also check
stack-switching mode. Avoid treating upstream `scripts/test.sh --dry-run` as
passive discovery. The fourteen real TCP tests cover registration/arguments,
timeouts, initial readiness, socket aliases/buffer overlap, byte budgets,
fragmented/coalesced streams, stale/cleared readiness, data before FIN,
unregister-before-close, batch fairness, owner thread, pending-to-established
registration, local write shutdown and reset injection.
Reset injection explicitly skips if the backend lacks `SO_LINGER`; use an
external Linux TCP peer to complete that validation without expanding this API.

The application-side wrapper and direct baseline share framing and sends with
the native benchmark. The [pilot protocol](../benchmark/protocol.md) defines the
comparison. The [meeting notes](josh-meeting-2026-11-03.md) preserve provisional
design questions for the instructor.

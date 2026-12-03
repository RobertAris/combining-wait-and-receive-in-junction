# Echo pilot protocol, 2026-12-01

This is the implementation contract for the first two-node pilot. The morning
node supplies build and correctness evidence. Measure only on the evening pair
after confirming the server backend, dedicated data path and client headroom.

## Wire and phases

Start a fresh single-threaded server per run. The client opens the requested
number of data connections in sequence and keeps idle connections open. Each
connection sends the single setup byte `H`. The server reads it before
registration, which establishes that TCP completed even when Caladan returns
early from accept. After registering all sockets the server sends the ready byte
`R` on the first accepted socket. The client consumes it before timing.

Each request and its echoed response are exactly 64 or 4096 bytes. Bytes 0–7
hold the unsigned global request index as an eight-byte big-endian integer.
Every remaining byte equals the low eight bits of that index. Warm-up starts
at index 0 and measurement continues the index sequence. Within each phase,
assign arrival `i` to connection `i % active`, starting again at connection 0.
The server echoes full frames verbatim and needs no per-request decoding.

Within each phase, schedule request `i` for monotonic time
`start_ns + floor(i * 1e9 / rate)`. Advance the schedule independently of
completions. Drain and validate all warm-up replies before starting the
measurement phase on the same connections. Save a row for every intended
arrival, including missed sends and failed or unfinished replies. Use a
finite drain deadline and keep the client queues bounded by the configured
request count and outstanding-data limits. Surface overload, lateness, and
errors. Use completion minus intended arrival for latency. Save actual send
and completion timestamps from the same client clock.

After all measured replies are validated, the client sends one `Q` on every
registered connection and expects one `K` from each, followed by clean EOF.
The server takes its final CPU sample and emits MEASURE_END before this
exchange. It detaches receive registrations before consuming the teardown
bytes. Control bytes never enter the frame parser or latency samples.
Premature closure, missing acknowledgments, surplus bytes or a deadline
failure invalidate the trial even if all requested echoes arrived. This
barrier verifies that idle connections survived the measured interval.

## Server comparison

Use one dynamic Linux x86-64 application binary. Select direct, wrapper, or
native mode at startup. Direct and wrapper execute on the unmodified LibOS.
Invoke the private ABI only in native mode inside the matching patched LibOS.
Use level-triggered epoll for both application paths. Keep one reader per
accepted TCP socket, a stable 4096-byte receive buffer, a 4096-byte cap,
eight results, a blocking wait for measured traffic and one nonblocking read
per returned socket per batch. Defer frame processing until the bounded
receives from that batch finish. Suppress stale reads. Handle EOF and errors
from the receive result and unregister before close. Direct mode needs only
its connection indices and read lengths. Wrapper and native expose the same
result layout. All modes use the same frame reconstruction and send path,
including partial writes, interruptions and bounded backpressure handling.
Retain failures and partial-frame EOF. Apply identical watchdogs per run.

Read guest event-loop thread CPU at the end of the final warm-up send and
immediately after the final measured frame has been sent. With zero warm-up,
take the starting sample at the ready barrier. Record the actual counts and
clock readings. The denominator is the client's validated measured echoes.
Accept CPU per request only for a complete, consistent run. Verify the guest
clock with busy and sleep controls. Record host runtime and iokernel CPU
separately with sampling brackets, process identities and clock resolution.
These CPU measurements overlap or cover different scopes and must be labeled.

## Pilot and evidence

Smoke-test 8 registered and active sockets, then use 64 registered with
8 active for the first paired runs. Calibrate light load using the direct
baseline alone. Freeze the rate before comparing variants within each
payload size. Target 5 seconds of warm-up and 30 seconds of measured traffic
using explicit request counts. Run five interleaved blocks for both sizes.
Record the actual order, counts, workload parameters and backend. Keep raw
timestamps, errors, completed throughput, scheduling lateness, per-run p99 and
CPU per validated request. A failed run or saturated client remains visible.
Raw output from the development backend does not enter the performance series.

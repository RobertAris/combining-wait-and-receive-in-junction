# Project glossary

Last reviewed: 2026-11-03. Interface descriptions below summarize the proposal;
they are intended behavior, not evidence of an implemented API.

| Term | Meaning in this project |
|---|---|
| Junction | The upstream library operating system being extended; this repository currently prepares and records the course project. |
| LibOS | Library operating system: OS services implemented in userspace for applications running in Junction. |
| Caladan | Junction's runtime dependency; inspect the pinned, patched submodule when tracing TCP and scheduling. |
| Readiness | A notification that an operation may make progress; it can become stale before the receive executes. |
| `epoll_wait` | Existing readiness-wait interface used by the Linux-compatible comparison. |
| Level-triggered | Readiness remains reportable while its underlying condition holds; the proposal's epoll baseline uses this mode. |
| Nonblocking receive | Receive attempts that return promptly when no bytes are available, instead of waiting for new data. |
| `EAGAIN` | The no-progress result expected when a nonblocking receive currently has no data; stale readiness must handle it. |
| `wait_recv` | Proposed opt-in native operation combining waiting with receive and returning connection-associated result records. |
| Copied interface | The main proposed interface copies received bytes into application-provided per-socket buffers. |
| Registration | A connected TCP socket and its receive buffer registered with the single event-loop owner. |
| Result record | A connection identifier plus received-byte count or EOF/error status; the precise ABI remains to be designed. |
| Batch limit | At most eight result records per proposed call; it must not wait for the batch to fill. |
| Per-socket byte budget | A fixed receive limit per serviced socket, kept equal across variants to control fairness and work. |
| Stale readiness | A ready registration whose receive no longer makes progress; skip it without restarting the timeout. |
| EOF / FIN | Orderly receive-side end of stream; pending bytes must be handled before reporting end of stream. |
| Reset | Abrupt TCP termination, requiring an error outcome distinct from orderly EOF. |
| Baseline | Unmodified Junction using a tuned level-triggered `epoll_wait` plus nonblocking receive loop. |
| Wrapper | Ordinary epoll and receive packaged to return the same records as `wait_recv`; controls for interface packaging. |
| Integrated variant | Native LibOS `wait_recv`; compare with both baseline and wrapper under the same workload rules. |
| Registered connections | All sockets registered with the event loop, including sockets receiving no current traffic. |
| Active connections | The subset receiving requests; vary independently of the registered count. |
| Framing | The echo workload's rule for delimiting requests in TCP's byte stream; TCP reads are not request boundaries. |
| Offered load | Requests scheduled by the load generator per unit time, distinct from completed throughput. |
| p99 latency | The 99th percentile request latency; the proposal measures from intended request arrival time. |
| CPU cost | Server CPU time per completed request; report network-processing CPU time separately. |
| Warm-up / repetition | Stabilization before measurement and independent repeated runs; the proposal calls for five repetitions per setting. |
| TUN/TAP | A development/correctness fallback, not an equivalent replacement for the proposed NIC performance setup. |
| Zero-copy stretch | Optional read-only TCP payload spans with explicit release, receive-window credit return, and bounded retained data. |

Use bytes, KiB, requests/s, and explicitly stated time units. Distinguish CPU time
from wall-clock time. Say "planned", "implemented", "tested", or "measured" according
to the available evidence. Consult the [experiment plan](../docs/experiment-plan.md)
for workload settings and [decisions.md](decisions.md) for adopted design changes.

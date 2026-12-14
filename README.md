# Combining wait and receive in Junction

[Read the six-page paper](report/wait-recv.pdf)

A TCP server typically calls `epoll_wait` to find ready sockets, then calls `recv` on each one. Junction’s `wait_recv` copies the available bytes into registered buffers during the wait. The experiments measure how much CPU this saves and whether it changes throughput or tail latency.

| Workload | Result |
| --- | --- |
| TCP echo | Copied receive reduced median event-loop CPU per echo against direct epoll in all 36 workloads. Under synchronized bursts it saved about 26 ns per echo, while median p99 latency rose at both payload sizes. |
| Memcached | At 850,000 offered operations/s, the corrected receiver delivered a median 8,805 additional valid replies/s over ordinary libevent (+1.17%). All eight matched pairs favored it. |
| One-way telemetry | Both receivers kept up with a 27.6 million-record/s offer. Copied receive used less guest-thread CPU per validated record in all six pairs. At 39 million/s, the senders fell behind, leaving the difference in receiver capacity unresolved. |

## Source and evidence

- [Native dispatcher](src/junction/net/wait_recv.cc), [public interface](src/junction/net/wait_recv.h) and [build and test instructions](docs/build.md)
- [TCP echo server](benchmark/echo_server.c) and [Memcached adapter](applications/memcached/memcached-waitrecv.patch)
- [Eight-socket echo confirmation](artifacts/echo-capacity/analysis/held-report/long.json) and [eight-pair Memcached results](artifacts/memcached-deadline/analysis/contrasts.json)
- [Telemetry results and interactive flame graphs](report/telemetry-capacity/README.md)
- [Rebuild the paper](report/README.md) or [regenerate its four figures](report/raw-replay/README.md)
- [Original project proposal](Proposal/B7_Junction_Research_Proposal_new.pdf) and [study notes](report/study-notes.md)

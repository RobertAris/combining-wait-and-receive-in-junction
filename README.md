# Where does Junction save a core?

Two experiments by Robert Jahnke for CIS 7000, Operating Systems for Datacenters, University of Pennsylvania. Both ask whether a change inside Junction delivers capacity a service owner can use while keeping tail latency within budget.

**[Open the five-slide presentation (PDF)](presentation/junction.pdf)** · [Seven-minute speaking notes](presentation/notes.md) · [Evidence and reproduction](evidence/README.md)

| Study | What the measurements support | Paper and implementation |
|---|---|---|
| **Initial project** · combined wait and receive | Native receive used less median event-loop CPU than both direct epoll and the application wrapper in all 36 echo settings. Five settings also used less runtime CPU with equal or lower p99 than direct epoll. Memcached batched real connections. Client pacing left peak capacity unresolved. | [Paper](papers/wait-recv.pdf) · [Junction patch](patches/junction/wait-recv-v1.patch) · [Memcached adapter](follow-up/waitrecv-service/memcached-waitrecv.patch) |
| **Follow-up project** · core placement for unmodified Memcached | With both jobs in Junction on three hardware threads, sharing the poller with quiet control helpers gained **15.6 percentage points of dedicated compression throughput**. All ten paired runs met the 200 µs whole-burst p99 target at 4,000 GET/s. Stock Junction was preferable when a host worker or a fourth SMT thread was allowed. | [Paper](papers/core-placement.pdf) · [Placement patch](follow-up/junction/control-share.patch) · [Enable and roll back](report/dec03/operator-decision.md) |

The [December 3 feedback and evaluation plan](report/dec03/remaining-tests.md) maps all four questions from the presentation to measurements and open tests. The next allocation prioritizes a sender-qualified Memcached saturation sweep and matched profiles. The follow-up has a separate replication plan.

## Find your way around

| To find | Start here |
|---|---|
| The talk and its editable source | [Presentation](presentation/), [build script](presentation/build.py) |
| Both papers and their build instructions | [Papers](papers/README.md) |
| Per-run results, raw records and figure regeneration | [Evidence guide](evidence/README.md) |
| The original interface, workloads and proposal milestones | [Design](docs/wait-recv-v1.md), [experiment plan](docs/experiment-plan.md), [proposal tier audit](handoff/tasks/2026-12-02-original-final.md), [echo harness](benchmark/), [borrowed-buffer and capacity experiments](extensions/) |
| The two Memcached workloads | [High-rate receive-path workload](follow-up/waitrecv-service/workload.md), [unmodified service and compressor protocol](follow-up/junction/protocol.md) |
| Versions and machine setup | [Source pins](report/dec03/revisions.json), [build procedure](docs/build.md) |

The [December 3 release](https://github.com/RobertAris/combining-wait-and-receive-in-junction/releases/tag/junction-combined-2026-12-03) contains the raw placement replay. The [December 2 release](https://github.com/RobertAris/combining-wait-and-receive-in-junction/releases/tag/junction-original-2026-12-02) preserves the original submission, historical presentations, and full echo archives at their original paths.

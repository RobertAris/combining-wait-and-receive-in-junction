# Current state

**2026-12-03.** The measured campaigns for both projects ended and both CloudLab hosts were restored. The [combined talk](../presentation/junction.pdf), [two papers](../papers/README.md), [source revisions](../report/dec03/revisions.json) and [raw replay](../evidence/README.md) are the active deliverables.

The copied receive API reduced median event-loop CPU across 36 echo settings. Five also reduced whole-runtime CPU with equal or lower p99 than direct epoll. On a GET-heavy Memcached worker, the native path batched several connections. The client timing criterion left peak capacity unresolved. [Receive paper](../papers/wait-recv.pdf)

On the same three physical cores with a single hardware thread per core, placing quiet control helpers with the poller allowed two guests to use separate cores. Unmodified Memcached met its 200 µs whole-burst p99 target at 4,000 GETs/s in all ten held pairs. The compressor gained 15.6 percentage points of dedicated throughput. A host compressor on stock IAS won its separate comparison. A fourth logical thread on stock IAS retained the patched guest's throughput. [Deployment constraints and rollback](../report/dec03/operator-decision.md)

Following Josh Fried’s feedback on the slides, the receive paper presents the three-arm echo comparison, the CPU accounting example and the offered-load cache sweep. Next, reanalyze identifiable functions in the archived echo profiles. When nodes become available, qualify the cache sender, bracket the service limit, and collect matched near-boundary profiles. The placement project’s next test is a second-machine replication. [Feedback and test order](../report/dec03/remaining-tests.md)

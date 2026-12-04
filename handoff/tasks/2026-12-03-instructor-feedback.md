# Instructor feedback and offline replay · 2026-12-03

The [evaluation plan](../../report/dec03/remaining-tests.md) records the four questions from the original-project presentation and the placement project’s replication work. This update uses measurements from the completed allocations. The next physical cache tests await new nodes.

The [cache figure](../../follow-up/report/figures/cache-curves.pdf) plots measured throughput, intended-arrival p99, foreground CPU and polling CPU against scheduled offered load. Independent review checked all 72 plotted values and pacing markers against the nine recorded pairs. At 73,800 ops/s, ordinary libevent met the pacing gate and native missed it. The [run rows](../../artifacts/extension-2026-12-02/memcached-waitrecv/analysis/curves.csv) and [held decision](../../artifacts/extension-2026-12-02/memcached-waitrecv/analysis/decision.json) retain their original values.

The figure job `delegate-5536a2f44be5ff839f1ef27b` timed out locally with Qwen before producing edits. Its cloud implementation passed ten tests. The first reviewer requested a correction to overlapping markers. The lead corrected the figure and tests. The managed job exhausted its check-time budget and remains blocked. A separate reviewer accepted the corrected patch after checking the plotted coordinates, final paper and test suite. The lead integrated it manually.

Using the [portable replay instructions](../../evidence/README.md), a clean source copy reproduced the cache figure, cache display data, echo joint decision and placement figure byte-for-byte. The cache manuscript section regenerated from the bundled inputs. Both six-page papers rebuilt. The two-project talk has five slides.

Cleanup removed ten superseded manuscript files from the local working directory after verifying each file against its exact archived bytes. The sealed research archive retains those sources.

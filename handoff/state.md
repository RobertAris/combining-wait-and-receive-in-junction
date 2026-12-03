# Current state

## Junction complete on 2026-12-02

The original runs finished at 19:31 New York. The copied path saved event-loop CPU throughout the 36-workload grid. Five workloads also improved whole-runtime CPU without higher p99 against direct. The borrowed API and release-delay experiments are complete. The final direct 4-KiB server sustained 384k/s and the reference sustained 480k/s. [Tier audit and verified inputs](tasks/2026-12-02-original-final.md), [restore guide](../artifacts/release-junction-final-2026-12-02/README.md).

## Borrowed receive validation on the restored physical pair

The reviewed Caladan lease and Junction ABI changes linked on amd114. The resulting runtime ran the copied TCP suite in both entry modes. Each passed 13 and skipped the locally generated reset. The borrowed-path measurement plan is frozen at 40 trials across two frame sizes and two release delays. [Correctness receipts](../artifacts/extension-2026-12-02/correctness/), [stretch protocol](../extensions/borrowed/evaluation.md), [frozen study](../artifacts/extension-2026-12-02/stretch-light-dec02/study.json).

## Earlier release checkpoint

**2026-12-02, 17:16 New York.** Physical work is closed. All 540 primary-grid and 36 temporal-repeat trials validated. Both nodes’ final evidence was hash-checked on the Mac. The client restoration completed. The server scheduler stopped, the guest address was returned and the session timers were retired. The server disposition is partial because 34 pre-existing hugepage files lacked project ownership evidence and were retained. [Final closure](../artifacts/cloudlab-2026-12-01/pair-329924/custody-closed.json), [final role transfer](../artifacts/cloudlab-2026-12-01/pair-329924/checkpoints/20261202T221459350596Z/transfer.json) and [release guide](../artifacts/release-2026-12-02/README.md).

## Verified

- The pinned baseline and copied native interface both built on Linux. Portable sanitizer checks passed. The native TCP suite passed in both entry modes, and an external peer verified connection resets in both modes. [Native implementation and test evidence](../docs/wait-recv-v1.md).
- The main grid completed 540 valid trials at all 36 planned workload settings, with three implementations, five paired blocks and 40,275,000 validated measured echoes. Median guest CPU fell in all settings against both direct epoll and the wrapper. Against direct, whole-runtime CPU fell in eight, tied in 23 and rose in five. Intended-arrival p99 fell in 19 and rose in 17. Five settings met the joint CPU and p99 criterion against direct, five against the wrapper and two against both. [Full grid and variation](results.md#r021---five-block-physical-sweep-across-36-workloads-2026-12-02).
- At eight active sockets and 6,000 4-KiB requests/s, the median whole-runtime saving recurred in a later period (0.078 then 0.073 µs/echo). Intended p99 fell in all five original blocks and three of six later blocks. Median combined runtime-plus-iokernel CPU fell by about 0.043% in each period. [Original study](results.md#r019---longer-paired-cpu-measurements-at-eight-active-sockets-2026-12-02) and [temporal repeat](results.md#r025---same-host-temporal-repeat-of-the-precision-comparison-2026-12-02).
- Twelve fixed-period diagnostic captures passed independent replay. At high 4-KiB load the application made 2.405/2.261/1.204 waits plus explicit receives per echo for direct/wrapper/native. No more than 0.0182% of successful waits returned multiple results. [Call counters](results.md#r020---calls-returned-batch-sizes-and-original-runtime-profiles-2026-12-02) and [profiles](results.md#r022---fixed-period-runtime-profiles-on-the-original-scheduler-2026-12-02).
- The 23 supplemental direct attempts and nine separate Linux controls established bounds on the end-to-end system. All four shapes lacked sufficient evidence for server-specific saturation. All 18 trials of a separate qualified 64,000/s stream completed and passed independent replay. [Upper-load bounds](results.md#r023---upper-load-range-and-saturation-attribution-2026-12-02) and [single-stream comparison](results.md#r024---one-active-stream-at-64000-requestss-2026-12-02).

## Saved evidence

The release comprises the morning build and runtime kits, physical raw evidence and role copies, and project source with the paper and presentation. The archive guide records member manifests, checksums, restore checks and reproduction commands. [Archive guide](../artifacts/release-2026-12-02/README.md), [physical evidence](../artifacts/cloudlab-2026-12-01/pair-329924/README.md), [paper](../output/pdf/wait-recv.pdf) and [slides](../output/pdf/wait-recv-presentation.pdf).

### 2026-12-02 19:05 ET checkpoint

Copied and borrowed correctness, 40 primary stretch trials and 40 retention trials have verified local copies. D37–D38 and R026 record the method and results. At this checkpoint the per-frame control was running on the physical pair. [New evidence](../artifacts/extension-2026-12-02/README.md).

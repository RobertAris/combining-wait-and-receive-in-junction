# Junction supplemental evidence, 2026-12-02

The original study finished 40 borrowed primary trials, 40 retention diagnostics, 20 per-echo controls and 52 sharded-client trials or controls. [Final proposal audit and results](../../handoff/tasks/2026-12-02-original-final.md), [paper and slides](../../report/final/), [final release](../release-junction-final-2026-12-02/README.md).

Use this directory with the [original release](../release-2026-12-02/README.md). Raw study directories, including unsuccessful diagnostics, are retained. Each run has its invocation, host/process observations, exact client rows and mirror verification.

- [Submitted proposal tier audit at the start of this work](operations/submitted-tier-audit.md). The 125% line describes the original release before this supplement.
- [Borrowed interface and reconstruction](../../extensions/borrowed/), [physical correctness](correctness/), [relink input](build-v2/), [host placements and transition receipts](operations/).
- [Copied versus borrowed primary trials](stretch-light-dec02/), [instrumented allocation/duration trials](stretch-retention-dec02/), [per-completed-frame hold control](stretch-frame-dec02/).
- [Registered multicore generator checks](../../extensions/sharded/protocol.md), [physical trials and reference controls](sharded/).
- [Managed implementation and independent checks](managed/), including manually reviewed results when a managed review exhausted its existing budget. The observed executor and review dispositions accompany the final portable release.


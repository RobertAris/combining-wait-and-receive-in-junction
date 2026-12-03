# Benchmark implementation and review, 2026-12-01

The planned Mac-to-CloudLab workflow is in the [morning checkpoint](2026-12-01-morning.md).
AI Lab session `session-20261201-012119-9899660f` holds the per-file review and
integration receipts. Each implementation used a separate worktree. This
table identifies the source of each deliverable and records superseded work.

| Deliverable | Managed job | Evidence and disposition |
|---|---|---|
| Original echo server | `delegate-4434a06a03106fe7f1580075` | Reviewed, integrated and exercised under Linux and Junction. |
| Pending-registration correction | `delegate-1eb6c31e487c7136ab67acc6` | Reviewed and integrated. Reconstructed the patch and demonstrated the regression on original and corrected runtimes. |
| Original client | `delegate-d52ffa85329aea9d83696f16` | Blocked on idle-socket lifetime. Its source was preserved for the changed wire contract. |
| Paired client/server handshake and teardown | `delegate-54974d6cdfd780de33ee20e7` | Reviewed and integrated. [Nine Junction trials and Linux checks](../../artifacts/cloudlab-2026-12-01/morning/evidence/paired-endpoints/). |
| Seeded trial schedule | `delegate-4843db02be77ac5eaa8a78d6` | Reviewed and integrated. Qualified for local Qwen. Automatic routing selected cloud after the local service refused the connection. [Fixture and actual plan](../../artifacts/cloudlab-2026-12-01/morning/studies/). |
| Precise client pacing | `delegate-848c23297bcdc3af85cd711d`, then `delegate-1890630cf94c60bbde46ccc3` | The first managed fixture could not bind a TCP listener on the Mac. The lead ran the original TCP fixture on Mac and Linux. The replacement job retained the same code, used connected sockets for its managed fixture and passed independent review. Integrated SHA-256 `901303edb5b3b15d030516846ab2b40ce959f1c03e3ae53162c32dfbb2855c42`. [30 Linux controls](../../artifacts/cloudlab-2026-12-01/morning/calibration/spin-control.csv). |
| Host CPU recorder | `delegate-57dc17ec4c458360856e341f` | Original job blocked. The lead preserved its patch and fixed a Linux nonleader TID check. Five real lifecycle checks passed. Its second recovery could not start checks within the original review reservation. |
| Profiling-time process identities and tick traces | `delegate-bd7bb31fbde694ed27dad21a`, then `delegate-798a4fadda5470bd7d3e60d8` | The lead stopped the first controller after its managed SSH check failed. The unchanged candidate passed the real unprivileged Ubuntu suite with 19 periodic snapshots. The replacement uses a portable proc-record fixture and preserves the prior work and remaining calls. [Linux evidence](../../artifacts/cloudlab-2026-12-01/morning/observer-review/linux-periodic/). |
| Offline analysis | `delegate-c0183fd43fa4c90b2040af00` | Original budget exhausted after review found unhandled optional status-count failures. The lead had checked six real TAP runs and corrected float offered-rate and producer compatibility. Retained the earlier analysis and all raw evidence. |
| Release-lag diagnostics, mixed-pacer exclusion and fixed-duration rate sweeps | `delegate-d19d6f2cc6aff850cb5bc5f5` | New data schema and required grouping extend the earlier analyzer. Both synthetic and real producer data remain necessary. |
| Remote trial controller | `delegate-dbbfa296e11f6022a2e063ad` | Independent review accepted after the recovery addressed dropped-SSH evidence handling. The first integrated two-block rehearsal is in [paired-tap](../../artifacts/cloudlab-2026-12-01/morning/studies/paired-tap/). |
| Causal clock observations for separate profiles | `delegate-2800da3b34f3e8d39d408d23` | Server monotonic timestamps are bounded by two client-side clock observations over existing management connections. [Design decision](../decisions.md#d12---measure-a-demonstrably-interior-profiling-interval-2026-12-01). |

The original D11 analyzer, clock witness and parallel calibration jobs exhausted
their original cloud budgets after the lead inspected and resumed each job.
The lead preserved the partials and corrected three issues. The analyzer now
uses release-to-completion overlap. The witness checks per-connection FIFO
timestamps and optional phase durations. The reference peer acknowledges
half-closed clients and distinguishes strict CLI EOF from held-open library
descriptors. An independent native reviewer accepted each corrected digest.
All four original fixtures passed. Six actual SSH profile windows reproduced
exactly, and the reviewer checked eight full peer exchanges. These local
integration approvals are separate from the original blocked controller
receipts. [Destination hashes](../../artifacts/cloudlab-2026-12-01/morning/lead-recovery/integration.json).

The relocated pilot runner (`delegate-7505492acdff0229fedda8e5`) was eligible
for Qwen. The local service declined the connection, so the cloud implemented
the change and an independent reviewer accepted it. All three restored
variants selected the correct private runtime. The compiled phase core
(`delegate-bb5f46e5582b49b88cb62173`), Python binding
(`delegate-21c6adb2ec8f488148eacef5`) and study selection
(`delegate-c525766790d8cb1e2a9a14fb`) passed their managed cloud reviews.

The managed implementations above ran in the cloud. The lead owns the Linux
runs, integration, and scientific decisions. Development controls on TAP and
Linux loopback cannot establish a physical two-node performance result.

The compiled study analyzer's original synthetic positive contained executed
Python commands despite a compiled label. The original job
`delegate-ef8ae666b38c8929b7a52d67` stopped and its partial work was
preserved. Six genuine compact Linux trials replaced that fixture. The new
job `delegate-8bd373ed31dbfe924d50a369` retained the three calls remaining
across both attempts. Its checks passed but its managed review budget
expired. After lead corrections to command, producer-path and probed-role
evidence, the native evaluation auditor accepted the integrated code.
A five-million-row run and independent oracle checked the final analyzer.
[Exact source hash and review](../../artifacts/cloudlab-2026-12-01/morning/generator-review/integration.json).

Two systems jobs ran out of their original cloud review capacity after
inspected recovery. The lead retained the implementations, fixed the
outstanding issues and obtained separate native reviews. The perf reader
(`delegate-2ee25fcdca5af05c69977a41`) reconciles raw vs. decoded sample
multiplicities, CPU modes and period counts. Six actual captures and
sixteen corrupt variants checked the correction. The two-SSH Linux peer
controller (`delegate-e76029b4685583bdd8e34719`) now preserves child
ownership and partial downloads on interruption. Two intentional real
interrupts exercised serialization and transfer, plus six normal short
runs on the final revision. Each original managed job retains its historical
blocked status. [Perf acceptance](../../artifacts/cloudlab-2026-12-01/morning/profile-reader-review/integration.json)
and [controller acceptance](../../artifacts/cloudlab-2026-12-01/morning/peer-controller-review/integration.json).

The reusable reference-control qualifier, `delegate-232dded2c618d99b03a6badf`,
was local-eligible. The local endpoint declined the connection and the
cloud implemented it. Three code/review passes and two inspected recoveries
retained the original seven-call limit. The managed receipt remains blocked.
The lead fixed command/endpoint corroboration, malformed receipt and raw
readiness/GNU time contradictions. A separate native auditor accepted
the final SHA, confirmed all 18 genuine controls and rejected the altered
receipts. The Mac compared the four three-repetition full-duration groups
with an independent raw tabulation.
[Final qualification and source hash](../../artifacts/cloudlab-2026-12-01/morning/qualification-review/integration.json).

The read-only network evidence collector, `delegate-1e202a5afe1bd32307005c97`,
routed to cloud under the server's systems-work rule. The independent
review accepted and the lead integrated it. On Ubuntu, all seven probes
completed on the management device and the TAP device retained the
unsupported driver statistics with its actual exit code.
[Mac and Linux checks](../../artifacts/cloudlab-2026-12-01/morning/verification/link-capture-integration.json).

The portable paired figure in `report/plot_paired_pilot.py` was implemented in its own worktree by cloud after the local service refused the connection. Managed job `delegate-5499e39f4dc3f705855be57e` passed independent review and was integrated. The report fixture checks all forty plotted block differences and eight median marks. [Figure receipt](../../artifacts/cloudlab-2026-12-01/morning/verification/paper-figure-integration.json).

The balanced planner in `delegate-25ff4f5eb278dd87cc84efd5` preserved historical schedules byte-for-byte and produced all thirty unique cases for the prospective physical pilot. The cloud implementation's isolated review lacked the complete runner/analyzer inputs on two checks, including an inspected verify-existing recovery. The lead then supplied consumer evidence from the actual project tree. A separate auditor reproduced the schedule and matched the runner and analyzer, and the lead integrated the exact reviewed SHA. [Planner receipt](../../artifacts/cloudlab-2026-12-01/morning/ordering-review/integration.json) and [consumer replay](../../artifacts/cloudlab-2026-12-01/morning/ordering-review/consumer-check-with-exits.json).

The separate cloud systems reviewer identified a cleanup exit-code error in the Jammy scheduler rehearsal and required proof of TAP device ownership. The corrected launch preserves the original PID/start tick, requires a new interface and matching scheduler fd, compares management identity after cleanup, and uses a 420-second supervised unit with a 20-second stop grace. [Reviewed commands](../../artifacts/cloudlab-2026-12-01/morning/compat-jammy/rehearse-returned-scheduler.sh).

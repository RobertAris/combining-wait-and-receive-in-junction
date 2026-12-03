# Open questions

All opened **2026-11-03**. These do not block documentation/setup maintenance.
Mark answers with their date and evidence; keep resolved questions for context.

## Final experimental scope (2026-12-02)

The two-node work and portable artifacts are complete. The data leave open where the Junction server alone saturates, how the effect generalizes to another host pair and whether a service operator could reclaim capacity from a shared poller. The original and later precision periods answer a same-host temporal question. Borrowed buffers remain an optional extension. [Load limits](results.md#r023---upper-load-range-and-saturation-attribution-2026-12-02) and [temporal repeat](results.md#r025---same-host-temporal-repeat-of-the-precision-comparison-2026-12-02).

## Q1: CloudLab readiness

**2026-12-01.** Work on the morning allocation ended at 07:45 New York, ahead of its 11:00 expiry. Both off-node runtime kits passed their restore checks. The evening session needs the two new host identities, expiration,
and an allocated data link between them. [Session record](tasks/2026-12-01-morning.md).

Owner: Robert. Target confirmed; account/project approval, SSH connectivity,
available node pair, image/kernel, persistent storage, and reservation schedule
remain unverified. Course project name: `CIS-7000-fa26` (local guidelines).

Update 2026-11-03: owner confirmed there is no active allocation and will create
one and send its SSH command. Initial recommendation: one physical c6525-25g,
Ubuntu 24.04 x86_64, up to four hours, Xen/VNC disabled. Wait for the actual target;
do not reuse September warm-up hostnames from expired experiments.
Owner reports a scheduled start of **2026-11-03 at 15:00 Eastern**. Readiness,
actual image/type, expiration, and SSH target remain unverified.

Next action: inspect the allocated host through the provided SSH command. Record
non-secret environment facts and a persistence plan; no private keys/tokens.

Update 2026-11-09: owner subsequently supplied `amd114.utah.cloudlab.us` and
`amd112.utah.cloudlab.us` as user `jahnke`, with expiration 15:48 New York today
(20:48 UTC). Both inventories succeeded; approved build work is active on
`amd114`. [Session record](tasks/2026-11-09-cloudlab-build.md). The 2026-11-03
schedule remains historical; these targets must be rechecked after expiration.

## Q2: Source arrangement

Owner: Robert + Codex during source setup. Resolved for v1 on 2026-11-03: fixed
upstream source is in ignored `vendor/junction` with a tracked manifest at
`junction.lock.json`. See decision D5 and [build procedure](../docs/build.md).
Native source now uses local branch/worktree `wait-recv-v1`, preserved as a
complete patch and hash manifest in `patches/junction/`. No fork or commit/push
was created. See [prototype details](../docs/wait-recv-v1.md).

Next action: build the unchanged baseline and the separately preserved variant.
After each code change, refresh and verify the patch/manifest before ending work.

## Q3: Revised milestones

Owner: Robert; scope feedback from Josh Fried as needed. Original October 8,
14, and 18 proposal targets are past; current completion is unverified. The
proposal targets finishing measurements on **2026-11-24**.

Next action: after the first successful upstream baseline, set realistic dates
for the copied API, 75% experiment, full sweeps, analysis, and report. Protect
time for measurement/explanation; do not silently expand into zero-copy work.

## Q4: Measurement and API details

Owner: implementation/evaluation work. Prototype choices now exist for result
layout, registration, caller-selected buffer/budget, microsecond deadlines,
FIFO/batch deferral, and EOF/error mapping. They remain provisional pending Josh's
input; see [the prioritized questions](../docs/josh-meeting-2026-11-03.md).
Frame format, offered-load generator/points, warm-up/run duration, and application
vs iokernel CPU accounting still need evaluation-specific decisions.

Next action: discuss the four meeting questions, compile/test the concrete native
path on Linux, then finalize the control/wrapper and measurement protocol. Do not
turn passing portable tests into a claim of working LibOS/runtime behavior.

Update 2026-11-09: source review found that the connected-only registration guard
also admits a pending nonblocking dial. Queue a controlled Linux regression for
rejection while pending and admission after completion, then fix enforcement
without losing terminal behavior for established sockets. First validation uses
accepted server sockets. [Finding and disposition](tasks/2026-11-09-readiness.md).

## Q5: Final presentation and check-in slot

Owner: Robert. Course session dates are known, individual slots are not.
Confirm via course announcements/sign-up before adding a personal deadline.

**2026-12-01 update to Q2–Q4.** Both upstream and revised native runtimes
built and passed their Linux correctness checks on the morning node. The
compiled and Python clients, matched server modes, original timeout,
registration lifetime and terminal-event regressions have executable
checks. The frame protocol, three CPU accounting scopes, pilot durations,
randomized block order and generator qualification are recorded. Select the
physical rates from measured controls on the evening pair. The November 24
measurement target has passed. The first dedicated-link objective
is the five-block light comparison at both payloads, followed by as many
complete prespecified sweep cells as the allocation allows. Final artifacts
are due 2026-12-15. [Protocol](../benchmark/protocol.md),
[correctness evidence](results.md#r003---native-tcp-validation-on-cloudlab-2026-12-01)
and [evening runbook](../docs/two-node-run.md).

**2026-12-02 update on the optional borrowed-span interface.** The pinned Caladan TCP implementation copies in `tcp_read_peek`. Its ordinary `tcp_read_wait` claims mbufs and restores receive-window credit before returning to the caller. A read-only pointer therefore needs a new transport-level lifetime and release protocol that survives reset and close. An evaluation would cap both visible bytes and the backing allocation, permit one outstanding batch, measure delay until release and compare a matched copied control. The copies in v1 avoid this lifetime dependency. A separate source-level question concerns a FIN-bearing mbuf whose payload exceeds the remaining read budget. The common upstream receive path marks ingress closed before testing that partial-read condition. Existing data-before-FIN tests passed; the observed tests do not identify that mbuf layout. [Native source pin](../junction.lock.json), [portable and Linux validation](results.md), [proposal tiers](../docs/experiment-plan.md).

The original project's direct server sustained all final 384k/s trials. The maximum server-only throughput and exclusive CPU cost of all network processing remain open. The copied and borrowed comparisons are complete for the measured conditions. [Final tier audit](tasks/2026-12-02-original-final.md).

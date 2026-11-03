# Open questions

All opened **2026-11-03**. These do not block documentation/setup maintenance.
Mark answers with their date and evidence; keep resolved questions for context.

## Q1: CloudLab readiness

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

## Q5: Final presentation and check-in slot

Owner: Robert. Course session dates are known, individual slots are not.
Confirm via course announcements/sign-up before adding a personal deadline.

# Decisions

## D1 - Shared Codex project context (2026-11-03)

Use one root `AGENTS.md`, onboarding, and shared handoff notes. Adapt the reference
template's evidence/provenance/update practices to this systems project.

Reason: this checkout begins as a single project, and routine corrections must
remain easy. Per-person duplicate context, project locking, and per-file
permission bookkeeping do not fit the current workflow. Actual Codex sandbox
controls remain authoritative. No global configuration was changed.

## D2 - CloudLab and HTML progress updates (2026-11-03)

Owner explicitly selected CloudLab as proposed and an offline HTML update page
for instructor Josh Fried. This confirms the target, not an allocation or
permission to reserve nodes, change host configuration, or publish the page.

Alternative considered: another Linux host; Markdown-only updates. Keep source
documents and detailed evidence in the repository, with the page as a concise
human-facing progress summary.

## D3 - Copied-buffer scope first (proposal, recorded 2026-11-03)

The submitted scope uses a native copied `wait_recv`, one reader per socket,
owning-thread close, bounded batches, and existing TCP/scheduling/send paths.
The app wrapper is part of the full evaluation and isolates integration from
interface packaging. Zero-copy spans with explicit release are the 125% tier.

Reason: obtain a working change and interpretable experiment before adding
buffer-lifetime and receive-window-credit complexity. This records the proposal,
not a newly implemented API or a claim that all details are settled.

## D4 - Preserve original proposal and course artifacts (2026-11-03)

Do not revise the original PDF/DOCX or erase old milestone dates as part of
collaboration setup. Record actual state, revised plans, and their reasons in
the handoff. A submitted milestone is a target, not completion evidence.

## D5 - Fixed upstream source and first build (2026-11-03)

The owner authorized beginning the fixed-revision build. Select upstream `main`
as resolved on 2026-11-03: `306b7d1b428b884c5b5bfe0461459e0570800eea`.
Keep an unchanged detached checkout at ignored `vendor/junction`, with a tracked
source/dependency/patch manifest in `junction.lock.json`. This preserves the
artifact repository's purpose without copying the entire upstream tree into it.
Native implementation still needs a preserved branch/fork or exported patch.

Start with the pinned CI's Rust 1.82.0, Release mode, and no snapshot samples.
Capture generated Cargo.lock and actual compiler/package versions. A dependency
compatibility adjustment must retain the initial failure and its explanation.
Compare Caladan/glibc patched trees, since `git am` committer metadata can change
their HEADs across identical installations.

The owner will allocate the first CloudLab node and send its SSH command. One
node is sufficient for compile work; the two-node measurement setup comes later.
No remote installer, reservation, or build was started during source preparation.

## D6 - Begin prototype before CloudLab build (2026-11-03)

The owner explicitly asked to start the first `wait_recv` implementation now and
prepare design questions for Josh. This supersedes waiting for a working baseline
before writing any native code; it does not waive baseline/runtime validation.

Use isolated branch/worktree `wait-recv-v1` at `worktrees/junction-wait-recv`,
preserve `vendor/junction` unchanged, and export all nine changed/new files into
`patches/junction/wait-recv-v1.patch` with hashes. No commit/push was made.

Provisional v1 choices: separate fd-backed wait-set, retained connected-TCP
references, direct PollSource observations, one nonblocking copied read/socket/
call, FIFO deferral, at most eight 16-byte records, caller-provided byte budget,
microsecond timeout, one terminal EOF/error record, creating-thread/process use.
The public C header uses existing context gateway 453 and private dispatch slot
511, which fits before the VDSO. It does not use a raw pthread-style shim entry
without syscall/signal context, nor an epoll/recv wrapper as the native path.

These are reviewable implementation choices, not instructor-approved final API
design. See [prototype details](../docs/wait-recv-v1.md) and
[meeting questions](../docs/josh-meeting-2026-11-03.md). Linux integration,
reset injection, and performance remain unverified; the first local validation
record is in [results](results.md).

## D7 - Reuse the handoff for AI Lab (2026-11-09)

Map the global AI Lab kit to this repository's existing `handoff/` using
[project.json](../.ai-lab/project.json). Keep `AGENTS.md` as the project-specific,
model-neutral entrypoint, with the kit-generated block managed separately.
Add a concise [project brief](../docs/project-brief.md) to startup context and
retain the original proposal, experiment plan, decisions, and result history.
The generated `open_questions.md` points to the established hyphenated log.

Reason: AI Lab resolves the Git root and uses one memory directory per project;
the existing shared handoff already contains the authoritative research state.
Alternatives rejected: a per-person copy, a second AI Lab result history, or a
copied model registry. D1-D6 and their scientific constraints remain in force.
AI Lab changes coordination and context loading, not the approved workload,
CloudLab target, or evidence threshold. No global registry edit or provider
switch in the current session is implied.

## Recording future decisions

Add a dated ID, decision, evidence/reason, rejected alternative, and consequences.
For a reversal, retain the original entry and mark it superseded by the new ID.
Record substantive API/evaluation deviations here and raise scope changes with
the instructor when needed; routine documentation fixes require no lock/unlock.

## D8 - Exact Rust retry toolchain (2026-11-09)

Supersedes only D5's initial Rust 1.82 choice. The first actual build failed
because resolved smawk 0.3.3 requires Edition 2024. Installed stable resolved to
1.99.1; select that exact version in the lock for both baseline and native.
Preserve 1.82 in `original_initial_rust_toolchain` and retain the original failed
run. The retry passed the manifest error but failed on userspace-header
constants, so this is not a successful-build claim. Source revisions, workload
and measurement contract are unchanged. [Evidence](../artifacts/cloudlab-2026-11-09/README.md).

## D9 - Preserve TCP and reject definite pending registrations (2026-12-01)

Query the existing connection status at ADD. Reject EINPROGRESS while
preserving established EOF, EPIPE and reset behavior. The caller remains
responsible for confirming handshake success because a failed dial and an
established-then-reset connection can share a terminal status. This avoids
changing any packet-processing path across the experimental variants.
[Regression and prior failing control](results.md#r003---native-tcp-validation-on-cloudlab-2026-12-01).

## D10 - Measurement boundaries and registered-socket lifetime (2026-12-01)

Use an open-loop client with per-request intended, send and validated echo
completion times, plus guest thread CPU and independent host runtime/iokernel
counters. An implementation review showed a client could validate all active
echoes after losing an idle connection. Use an untimed setup and teardown
exchange on every fd to validate the registered count. Interleave direct,
wrapper and native within five blocks at each fixed workload. The first
two-node pilot has 64 registered and 8 active sockets with both proposal
sizes. [Wire protocol](../benchmark/protocol.md) and
[retained client review](../artifacts/cloudlab-2026-12-01/morning/client-review/report.md).

## D11 - Verify client pacing before interpreting p99 (2026-12-01)

The initial Linux loopback timing control found 99th-percentile send lag
above 2 ms at 100 requests/s for both payloads. The installed CPython
EpollSelector rounds positive timeouts to milliseconds. Retain that client
mode as a diagnostic control. Use a dedicated client CPU and test continuous
nonblocking socket polling for physical runs. Record a release timestamp
when each scheduled arrival is handled, before enqueueing it, plus phase
thread CPU and the largest per-connection outstanding queue. Keep latency
anchored to the intended arrival. Validate the pacing choice at both sizes on
a fast Linux echo peer before examining treatment effects. A busy polling
thread requires a higher-rate control to establish service capacity.
[Linux loopback trials](../artifacts/cloudlab-2026-12-01/morning/evidence/linux-loopback-v2/)
and [isolated selector timing](../artifacts/cloudlab-2026-12-01/morning/evidence/wakeup-control/).

## D12 - Measure a demonstrably interior profiling interval (2026-12-01)

The first whole-process profiles captured startup as well as the request
loop. The direct profile attributed 8.91% of sample weight to
`ioqueues_init`. For separate profiling repeats, capture runtime and iokernel
samples in server Linux monotonic time and keep both process identities.
Use causal observations over the management connection to bound an interior
window after the first validated measured reply and before the last intended
request. This works without aligning the two machines' clocks. Report
resolved, unresolved, lost and throttled events and retain raw captures.
Normalize interior process CPU by elapsed time. Full guest CPU per validated
request continues to use the server's own measured frame boundaries.

This requires timestamped per-process tick samples throughout a profiling
repeat and early publication of checked leader identities for perf attachment.
The first host observer collected marker samples only. Its independent review
also found that Linux worker TIDs could pass its process check. A lead
correction rejected worker TIDs in a real Linux fixture, but the original
packet's remaining runtime was reserved for review and its final checks
could not start. Preserve that packet as blocked. The profiling extension
uses the corrected source and requires actual Linux lifecycle and trace checks.
[Whole-process profile](../artifacts/cloudlab-2026-12-01/morning/evidence/profile-pilot/direct/report.txt)
and [Linux identity test](../artifacts/cloudlab-2026-12-01/morning/evidence/observer-leader-calibration/check.json).

## D13 - Fix CPU placement before physical calibration (2026-12-01)

Use one NIC-local physical core each for control, the software dataplane and
the event loop. On the AMD morning node, the ascending logical list 2,3,4
and launch affinity 2,3 put control and the DPDK helpers on 2, dataplane on
3 and the attached guest on 4. Reserve one IAS kthread with zero spinning,
one maximum kthread and LC priority. Keep this common to every physical
variant. Earlier TAP tests used a burstable guest and a wider scheduler mask.
Record actual CPU and sibling topology and each thread's allowed list on
new machines. Select a supported fixed frequency common to both hosts and
all treatments, save initial policy settings, then restore them when done.
The rehearsal held the selected cores and siblings at requested 2.4 GHz with
boost already disabled. Sysfs bounds document the policy. An observed clock
or cycle counter is needed to report realized frequency.
[Configuration and CPU policies](../artifacts/cloudlab-2026-12-01/morning/evidence/restricted-tap/)
and [sampled process placement](../artifacts/cloudlab-2026-12-01/morning/evidence/restricted-doubling/s64-r1000/proc-placement.log).

## D14 - Calibrate a compiled client for higher offered rates (2026-12-01)

On separate Linux cores, two replicated eight-worker peer controls with
4-KiB requests reached the Python client's 256-per-connection bound during
warm-up at 60,000 and 100,000 requests/s. Both runs at 40,000/s completed.
The 64-byte controls at 100,000/s completed at about 68,000/s. These runs
establish a limit of this client/peer setup. Preserve the Python implementation
and its validated light-load path. Add an optional compiled phase loop, with
the same integer arrival grid, validated payload, socket lifetime, queue cap,
phase boundaries and timestamp meanings. Retain one engine across every
compared cell. Select it from independent physical controls before the measured
comparison. [Peer controls](../artifacts/cloudlab-2026-12-01/morning/calibration/parallel-capacity.csv).

Use 32-byte records, bounded to four million requests per phase and five
million combined for the compiled engine. This covers 35 seconds at 125,000/s
with at most 160 MB of raw row storage. Output serialization, raw transport
and analysis have additional memory/time costs. The original cap remains one
million combined for Python. Record engine, pacing, implementation hashes,
warm-up duration and measurement duration with each study. For physical
controls require full validation and achieved rate within 2% of target on
three runs at 1.25 times the candidate load. Inspect release delay and queue
growth. Flag a primary-p99 shift greater than the larger of 2 microseconds
and 5% when changing the origin from intended arrival to actual release.
Declare the selection for each payload before comparing variants. These
operational tolerances apply only to generator qualification.

## D15 - Select the light-load generator from independent controls (2026-12-01)

Before running the restricted TAP pilot we fixed 1,000 requests/s, both
payloads, 64 registered and eight active sockets, five interleaved blocks,
and seed 1112026. The prior same-node Linux fast-peer control had its own
two SSH endpoints and separately pinned cores. Apply D14 to three prespecified
1,250/s repetitions per payload and engine. The existing Python generator
met the reserve and timing-origin criteria at both sizes. The compiled
generator met the throughput condition and exceeded the allowed timing
shift in every repetition. Select Python for this TAP pilot. Repeat the
qualification on the physical pair before selecting its generator.
[Prespecified schedule and selection](../artifacts/cloudlab-2026-12-01/morning/calibration/paired-ssh-controls/pilot-selection.json)
and [raw control metrics](../artifacts/cloudlab-2026-12-01/morning/calibration/paired-ssh-controls/timing.csv).

## D16 - Preserve the primary build and test Jammy compatibility separately (2026-12-01)

The portable Noble runtime requires newer host symbols than stock Jammy
provides. Reproduce the eleven absent constants with the authenticated Jammy
packages. For an alternate build, derive an exact compiler response file
from the working Noble preprocessor and pass it only when compiling the
unchanged syscall trace-name table. Use identical flags in baseline and
native, verify the original patch digest and capture the actual compiler
invocations and runtime requirements. This tests a possible fallback for
a new allocation. The primary Ubuntu 24.04.5 runs keep their original inputs.
[Probe and launcher](../artifacts/cloudlab-2026-12-01/morning/compat-jammy/)
and [host ELF requirements](../artifacts/cloudlab-2026-12-01/morning/evidence/evening-restore/elf-requirements.log).

## D17 - Counterbalance variant order prospectively (2026-12-01)

The fixed-core 64-byte pilot's random schedule happened to put direct before
native in all five blocks. At 4 KiB, direct preceded native twice. Retain
the frozen schedule and all observations. A within-block order effect could
contribute to the observed 64-byte latency pattern.

For the prospective physical pilot and larger sweep, retain seeded random
order of workload conditions within each block. Within a given registered,
active, payload and rate combination, shuffle the six permutations of direct,
wrapper and native and use each once before drawing a fresh sequence.
With five blocks every pair appears in each relative order two or three
times, and every variant appears in each position once or twice. Use the
existing declared seed 1112026 for the light pilot. Freeze the schedule
before measurement, retain its exact order and keep the historical method
available for replay. This decision uses the recorded ordering and leaves
the two primary outcomes, load, durations, CPU scopes and inclusion criteria
in place. [Original schedule](../artifacts/cloudlab-2026-12-01/morning/studies/restricted-light-tap/study.json).

## D18 - Repeat the light-load treatment with counterbalancing on TAP (2026-12-01)

Before collecting the follow-up, freeze the same restored scheduler, CPUs,
generator, rates and phase lengths as R008 and change the variant order as
specified in D17. Run all 30 cases in a new study. Report both series and
all incomplete blocks. Compare signs and magnitudes within each series.
This later run shares the morning node, so a difference between the two
series cannot by itself identify the cause of a change. Reserve the
dedicated-link inference for the evening hosts.
[Frozen follow-up](../artifacts/cloudlab-2026-12-01/morning/calibration/counterbalanced-followup.json).

## D19 - Prioritize the physical pilot and a resolvable CPU comparison (2026-12-01)

Before seeing any physical measurements, keep the copied API, direct and wrapper controls, both payloads, and D17 counterbalancing. First complete the proposal's five-block, eight-active light pilot with its existing five-second warm-up and 30-second measured phase. Freeze each rate from direct-only probes and independent client reserve tests on the actual link. Record every failure.

The next priority, if the allocation can support it, is one qualified, sustainable intermediate offered rate per payload, keeping 64 registered and eight active for continuity. Select it from the predeclared direct-only throughput bracket before the three-way comparison. For this separate series, target at least 300,000 measured completions per case when the generator and reservation allow. Choose duration before comparing variants and keep it equal across variants within each setting. At the morning host's 100 Hz tick, 30,000 and 300,000 requests give one-tick increments of 0.333 and 0.033 µs/request, respectively. At 5,000 requests/s the latter takes 60 measured seconds. This rate is an illustration. Recompute from the evening tick rate, client capacity and available time. The one-tick increment describes counter granularity. Window alignment, scheduling jitter and between-block variation still affect uncertainty. Each paired block is one unit of replication. The existing planner uses one duration for both payloads. Choose a common duration that fits the approved generator limits and record the achieved granularity for each payload if the slower one falls short of the target.

Report guest, host runtime and iokernel accounting separately with individual paired differences and p99 from intended arrivals. Use separate explanatory profiles to see where CPU is spent. If a mechanism remains ambiguous, the most direct additional diagnostic is the distribution of returned batch sizes and actual wait/receive calls per completed request in a separately instrumented trial. A smaller guest-only cost with unresolved whole-runtime change or inconsistent p99 answers the course project question with its scope stated. After the pilot and intermediate comparison, use remaining time for the proposal grid and profile cases. Physical measurement, rather than a new API or zero-copy stretch, is the current critical path.

[Scientific basis and both fixed-core series](results.md#r010---counterbalanced-light-load-repeat-on-tap-2026-12-01) and [two-node execution](../docs/two-node-run.md).

## D20 - Use a single available evening node for finer CPU accounting (2026-12-01)

At 20:15 New York the owner reported that CloudLab showed one node ready. Its SSH endpoint and whether the other role is assigned remain unknown. After the first login, verify its boot, allocation, expiry and filtered manifest. If both assigned nodes become available, run the dedicated-link procedure. If only one is available, restore the saved runtime, rebuild the kernel modules for its running kernel, and run the baseline and native TCP tests before measurements. Close the previous allocation's TAP evidence separately.

For one-node TAP work, target 1,000 intended requests/s, 64 registered and eight active sockets, 64 B and 4 KiB, five counterbalanced blocks and seed 1112026. Recheck client reserve at 1,250/s on the new boot under D14–D15. Choose one eligible generator for both payloads, preferring Python when both qualify. Use a five-second warm-up and 300-second measured phase for all three variants. At 100 ticks/s, 300,000 completed requests give a one-tick increment of 0.0333 µs/request. Record the actual host tick rate, individual block changes, request errors, timeouts, intended-arrival p99, and separate guest, host runtime and iokernel CPU. The study tests whether a whole-runtime difference is resolvable on a shared-machine TAP deployment. Preserve its data as a separate study on this allocation. Switch to the physical pilot following a verified second login, finishing any live case and retaining incomplete blocks. [Conditional schedules and acceptance rules](../artifacts/cloudlab-2026-12-01/evening/single-node-plans/plan.json).

## D21 - Record firmware-managed clocks on the physical pair (2026-12-01)

The ready physical allocation is Utah experiment `jahnke-329924`, 23:00 New York on December 1 through 15:00 on December 2. Both EPYC 7302P hosts report zero Linux CPUFreq policies, built-in acpi-cpufreq, the same P0 definition and the same boost-enabled HWCR setting. The preparation inventories show that actual clock rates vary. An OS-requested 2.4 GHz condition like the earlier TAP treatment cannot be reproduced on this pair. Before examining any comparative outcome, preserve the as-allocated firmware policy and fixed core placement throughout calibration and all three implementations. Read the hardware settings and APERF/MPERF counters without register writes. Report the ratio of counter changes by core and case where available. The scheduled-process CPU clocks and iokernel CPU remain separate primary metrics. Counter ratios describe effective active clocks across the bracket, including setup/teardown when sampled outside the request phase. Interpret CPU and p99 under this firmware policy, retain all runs and do not pool with the fixed-frequency TAP results. [Physical host records](../artifacts/cloudlab-2026-12-01/pair-329924/) and [AMD Family 17h Model 31h register reference](https://www.amd.com/content/dam/amd/en/documents/processor-tech-docs/programmer-references/55803-ppr-family-17h-model-31h-b0-processors.pdf).

## D22 - Select physical load points from direct-only evidence (2026-12-01)

Before the exploratory bracket, fix 1,000 requests/s as the light candidate. Evaluate the seven planned rates separately for each payload and each of the four connection-count corners. Require a successful run with full request validation and achieved throughput of at least 98% of offered. Inspect the interior one-second bins. Two consecutive bins with fewer than 98% of offered completions and increasing scheduled-minus-completed backlog flag sustained overload. A p99 at least twice the low-rate value and at least 10 µs higher flags a possible latency knee. These thresholds choose follow-ups. A server saturation claim requires repeat direct trials bracketing the boundary, client reserve at the adverse rate, timely releases and repeatable throughput loss with queue growth. If the generator or fast peer fails, report the tested range and the unresolved limiting component.

Select the highest shared sustainable rung per payload and the tested interior rung nearest the geometric midpoint between light and high, breaking ties downward. Confirm active 16 with direct trials before freezing the final grid. Independently qualify candidate rates with three 1.25× Linux-peer controls per payload and engine under D14. Cover the high-cost shapes with 256 registered and one or 64 active, plus the actual 64 registered and eight active for D19. Step down to the next tested rung if reserve fails. Qualify one common engine for comparative cells. Use a fresh same-boot Linux route and neighbor check after returning the experimental IP, then restart and record the scheduler before guest comparison.

Keep the 30-case pilot and D19 before the wider sweep. D19 targets at least 300,000 measured echoes per case at a common duration of at least 30 seconds across the payloads, subject to generator limits. The full design has 540 trials, a five-second warm-up, three offered rates per payload, and five counterbalanced repetitions per condition. Use 30 measured seconds when observed CSV sizes and end-to-end case times fit. If storage or time would preclude the full design, predeclare a shorter common measured duration for the sweep, preserving the distinct longer D19 series. Preserve all failures and freeze complete five-block subsets before reducing coverage. The 14:20 New York workload stop reserves time before 15:00 expiration. [Direct bracket design](../artifacts/cloudlab-2026-12-01/pair-329924/rate-probe-plan.json) and [physical runbook](../docs/two-node-run.md).

Collect pure user-cycle profiles in a separate series. A diagnostic copy of the guest may also count application-visible wait returns, explicit receives and byte totals over the warm-up and measured loops combined, with output after completion. State that epoll returns readiness records and native returns resolved records. These observations can explain batching and boundary crossings; only the uninstrumented trials supply comparative CPU and latency.

## D23 - Use verified guest DirectPath queues for performance (2026-12-02)

The independent pilot audit reproduced all 1,050,000 request records and exposed a deployment issue. Although packets crossed the real 25-Gb/s LAN, each R013 guest printed Junction’s warning against performance benchmarking with DirectPath disabled. Classify R013 as a measured comparison of the iokernel-forwarded configuration. It establishes end-to-end functionality on this pair. The main performance claim requires a separate run with DirectPath enabled. Retain the original counters and keep all 13 completed forwarded baseline probes and the 43 unattempted entries.

The matched binaries support explicit Caladan queue steering on the ConnectX-5 PF. Append `enable_directpath qs` to a new guest configuration. Preserve the server PCI function, kernel binding, MTU, scheduler arguments, workload, CPU placement and firmware treatment. The guest obtains its NIC identity from the scheduler. The matched TCP suites and six separate packet smokes verified DirectPath enabled, PCI 0000:41:00.0, queue-steering selection and successful traffic. Verify the selected path on each completed performance guest. Separately trace positive hardware receive batches and successful sends inside each guest variant with per-process return probes. Remove those probes before uninstrumented timing. Reuse the same-boot Linux controls for the unchanged light-load generator; confirm the 1,000/s point against direct on QS first. Repeat the full 30-case pilot and direct-only calibration under distinct qs-* study names before applying D22. The two guest treatments have separate results.

[Forwarded warning](../artifacts/cloudlab-2026-12-01/pair-329924/studies/physical-pilot/runs/b1-r64-a8-s64-q1000-direct/server/server.log), [forwarded closure and transfer](../artifacts/cloudlab-2026-12-01/pair-329924/checkpoints/forwarded-stopped.json), [explicit guest configuration](../artifacts/cloudlab-2026-12-01/pair-329924/directpath-qs.config), [TCP proof](../artifacts/cloudlab-2026-12-01/pair-329924/directpath-qs-guest-proof.log) and [queue-steered packet smokes](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-smoke/).

## D24 - Confirm the upper end of the tested load range (2026-12-02)

The full matrix uses three sustainable and independently qualified rates per payload. Those rates answer the paired comparison. To locate the throughput boundary, reserve separate direct-only tests with 256 registered sockets and 64 active for each payload, then one active if time and storage allow. This choice precedes the queue-steering bracket. At each shape use the first adverse rung above a sustained lower rung in D22. If all seven rungs sustain the offered rate, extend in order to 96, 128, 192 and 256 thousand requests/s, within the compiled client's phase cap. Preserve the first observation and repeat the adjacent lower and adverse rates twice. Use the same compiled client, five measured seconds and two seconds of warm-up as the exploratory bracket. Further ascending rates have low priority once a boundary is bracketed. A stopped or invalid trial retains its failure classification.

Before attributing a boundary to the server, require an independent Linux reference-peer control at 125% of the adverse rate, three times at the same registered and active counts. Use five seconds of warm-up and 30 measured seconds wherever the recorded client cap permits. Use the same two and five seconds as the exploratory probe for a higher rate that cannot fit the standard control duration, and identify that shorter scope in any conclusion. Check complete records and achieved throughput, growth in scheduled-minus-completed backlog, and the timing-origin shift of the client against D14 on repeat direct trials. A throughput ceiling without successful headroom controls or timely release on Junction establishes only a limit of the tested system. The primary matrix, its rate selection, and the five-block CPU comparison keep their original definitions. [Load selection](#d22---select-physical-load-points-from-direct-only-evidence-2026-12-01).

Before seeing the comparative grid, report every planned condition with its completion and matched-block count. Use within-block native-minus-direct and wrapper-minus-direct differences and give per-condition medians and observed ranges. Across settings, count the signs of complete-setting medians descriptively; each condition contributes once. The 180 planned matched triplets share one physical host pair. Treat the higher-count intermediate series separately from the light pilot if their load generators differ. An assertion of p99 non-inferiority would require a separately justified margin. Use variability and measured direction for the present question.

## D25 - Resolve the client timing failure at 256 registered connections (2026-12-02)

The original compiled client passed all 56 physical direct echo trials, with all seven rates sustainable in every measured corner. At the mandatory 1,250/s independent Linux control with 256 registered and one active, all three 64-byte trials achieved the rate, but changing the clock origin reduced p99 by 15.155–16.412 µs. The allowed change was 7.422–7.495 µs. The C event loop calls poll on every registered descriptor before its next release check even when no echo is outstanding. Its polling cost is a candidate explanation. The comparative grid has not begun. [Original source](../benchmark/phase_engine.c), [failed reserve](../artifacts/cloudlab-2026-12-01/pair-329924/controls/rsv-c-poll-v1-s64-q1000-r256-a1/qualification-64-c-poll-v1.json), [exploratory direct ledger](../artifacts/cloudlab-2026-12-01/pair-329924/qs-direct-candidates.json).

Test the existing Python epoll client as a fallback. Separately build a bounded revision of the C poll loop with the existing phase ABI, preserving the exact intended-arrival grid, row clocks, socket and idle-error validation, round-robin assignment, field validation, frame generation, limits, drains and final full-fd check. Service active sockets in the frequent polls, check all registered descriptors periodically, and avoid starting a full scan in the brief pre-arrival window when no request is outstanding. All declared sockets must still be observed and validated. Preserve the old source and shared library, and qualify the new build under its own SHA. The implementation must pass the existing independent socketpair and client tests and fresh timing controls before comparison. Different library hashes define distinct treatments.

Prefer the revised C library if it passes both light corner controls and independently qualifies three common-grid levels per size. Otherwise evaluate the Python fallback or a separately identified scalable event loop without relaxing D14. Repeat the direct-only calibration of the selected generator on the same hardware, confirm active 16 and 64-registered/eight-active intermediate points, and qualify reserve on Linux for each selected rate. Rate-selection evidence for the original C library remains available. Preserve all failures. Both payloads and all three server variants in a given primary series use the same selected generator revision. The existing 30-trial Python light pilot remains a separate series.

## D26 - Report p99 sensitivity to the observed client release schedule (2026-12-02)

The 56 revised direct-only probes validated all echoes at the offered rates. At 1,000/s, all eight corner cases met the previously defined timing-origin bound on their own Junction traces. At 64,000/s, four of eight met it. The earliest physical comparative pilot used a separate Python client. The compiled three-variant matrix has yet to begin. For each condition in the compiled matrix report the intended-arrival p99 as primary, with full planned and valid counts. Describe how many valid runs meet the D14 timing-origin bound on their actual measured trace. For each five-block native/direct or wrapper/direct comparison, also compute the median within-block p99 difference using the actual client release timestamp as origin. Count reversals of the median's sign across complete settings, giving each setting one weight. Preserve ties and all valid trials. Release-origin latency begins after dispatch and can conceal client queueing. Its role is to show the sensitivity of the conclusion to that delay. Use the independently qualified common rates selected by D22/D25. [Revised direct-only traces and CSVs](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-revised-bracket/analysis/).

## D27 - Qualify a load generator that services only sockets with outstanding work (2026-12-02)

Before any compiled-client three-way comparison, the D25 binary sustained all 56 direct trials. Its 64 B independent controls excluded every originally tested rate above 2,000/s. With 64 active sockets, the candidate rates 8,000, 16,000, 32,000 and 64,000/s each failed one or more of the three required controls. At 4,000/s one of the one-active repeats exceeded the timing bound. There can therefore be no three distinct D25-qualified rates on the original ladder for this payload. The higher-rate trials and every failed control remain part of the record. [Independent controls](../artifacts/cloudlab-2026-12-01/pair-329924/controls/).

Use the same single client CPU and frame validator. Test a separate opt-in compiled treatment which sends immediately when a request is really admitted to its queue and performs frequent polls only for descriptors with outstanding work. All registered descriptors remain under periodic and final health checks. While responses are due, the loop services them without an artificial pre-release wait. Between ready descriptors it checks real time and admits any newly due requests. Preserve actual intended, release, final-send and completion clocks, bounded queues and per-socket ordering, phase limits, all terminal semantics and error records. This changes only the independent client. Record the exact Linux binary. Statically and dynamically verify all three code paths before switching. Screen on Linux at 125% of 1,000 and 8,000/s, at both payloads with 256 registered and 64 active, then run the same candidate-specific controls including one-active corners and 64-registered/eight-active middle. Select using the same D14/D22 thresholds. Recalibrate the chosen engine on Junction independently, confirm actual rates and retain selected rates and binaries for all three server variants. Do not pool treatments.

If the sparse implementation cannot support three levels, refine the D25 bracket with 1,250, 1,500, 1,750, 2,500, 3,000 and 6,000/s. Only rates sustained across the direct corners and passing all independent reserve repetitions enter the matrix. Report the difference between the reserve-qualified comparison range, the wider direct throughput range and any demonstrated server saturation. The physical light pilot remains a completed, separate study.

For sparse-client screening, evaluate both payloads at 1,000 and 8,000/s with 256 registered and 64 active. If a payload fails the latter, screen it at 4,000/s. Proceed with this client if it passes the light check and at least one of the two larger checks at each size. The full direct bracket adds 1,500, 3,000 and 6,000/s to the original seven rungs, with the existing per-rate reserve requirements applied before the matrix. The low-rate D25 fallback retains its own source, controls, expanded direct bracket and library identity. [Frozen sparse design](../artifacts/cloudlab-2026-12-01/pair-329924/sparse-rate-probe-plan.json) and [fallback design](../artifacts/cloudlab-2026-12-01/pair-329924/refined-rate-probe-plan.json).

## D28 - Estimate the additional effect of moving the wrapper into Junction (2026-12-02)

The physical light comparison is already known. Before the compiled-client comparison, specify a secondary contrast for the proposal's wrapper control. For each complete, analyzer-accepted triplet, subtract the wrapper's metric from the native metric in the same block and workload. Use the guest, whole-runtime and iokernel CPU per completed echo, intended-arrival p99 and achieved throughput. Retain the individual differences and range. For settings with all five triplets, summarize the median and give each setting one vote in the lower, tied and higher counts. List incomplete coverage. Comparing variants in the same block preserves order matching. The comparison estimates the combined effect of the native implementation under this workload. Its components include the native entry, readiness handling and receive implementation. Diagnostic call counts and profiles help interpret the differences. [Evaluation contract](../docs/experiment-plan.md) and [canonical triplet pairing](../benchmark/analyze.py).

## D29 - Conditional higher-rate comparison at one qualified workload (2026-12-02)

The 64 B, 256-registered, one-active scheduled-poll client passed all three independent 125% Linux controls at candidate rates of 64,000, 32,000 and 16,000/s. In the original D25 direct-only bracket the corresponding direct rates sustained throughput and passed the timing-origin bound. At 64,000/s, adjacent interior seconds had 64,000, 63,996 and 64,004 final request writes. The direct p99 was 1,059.577 µs from intended arrival and 982.586 µs from the final write. Three 80,000/s Linux reference p99 values spanned 1,085–1,114 µs. The independent client controls establish rate reserve and bounded release delay. The host pair and both endpoint stacks contribute to absolute latency.

After closing the original grid and D24 guest/reference collection, run at most one additional shape if the entire series and independent copies fit. Before observing secondary outcomes, select the highest of 64,000, 32,000 and 16,000/s above the primary 64 B high that passes the exact-shape Linux controls, full validation, sustained throughput, D14 timing-origin bound and at least 98% of the target final writes in every interior second in **both** D25 direct-only brackets. Freeze the chosen rate with both schedule and analyzer hashes, exact control, and the scheduled-poll binary identity. A later insufficient time or storage budget skips the secondary.

Use 64 B, 256 registered, one active, two seconds of warm-up and five seconds measured, with six blocks of direct, wrapper and native so each permutation occurs once. Keep the server binaries, Linux client ELF, hardware-queue configuration and placement fixed. Verify the fresh scheduler boot/identity and actual guest queue activity after the D24 Linux phase. Report all outcomes, achieved throughput, guest/runtime/iokernel CPU, intended p99, release-origin and final-write-origin p99 and per-second counts of actual releases, final writes and completions. Show the distribution of final writes per millisecond. Retain partial trials and timing excursions. Count the signed differences within each complete triplet. This series measures the three implementations under one high offered stream on this pair. It supplements the common-grid comparisons and D24's separate test of server saturation. [Original D25 ledger](../artifacts/cloudlab-2026-12-01/pair-329924/qs-revised-direct-candidates.json) and [exact independently recorded 80,000/s controls](../artifacts/cloudlab-2026-12-01/pair-329924/controls/rsv-scheduled-s64-q64000-r256-a1/).

## D30 - Describe the network work sampled inside the DirectPath runtime (2026-12-02)

The iokernel process has a separately measured CPU time. The hardware-queue configuration also executes network work in the Junction runtime. Before the two dedicated physical profile series, define an additional diagnostic. Use the exact deployed baseline and native ELF files, their debug line tables and text symbols. A symbol qualifies when every matching function definition's entry resolves to Caladan's `runtime/net/` subtree. For user-mode leaf samples of the correct runtime process, strictly within the previously verified measurement cut, require the exact binary's mapped DSO path and a qualifying symbol. Divide their summed event periods by the summed periods of all interior runtime samples. Give the sample counts, unknown and non-user period shares and the leading named functions. Include every diagnostic trial disposition and keep the dedicated iokernel accounting.

The ratio describes time sampled in named function bodies on this build. Shared helpers, inlining, unresolved addresses and networking outside the chosen source tree limit attribution. Performance-counter periods measure cycles; the ratio does not produce a separate number of CPU seconds. Guest and runtime CPU continue to use their original clocks. [Profile calculator](../benchmark/summarize_profile.py), [archived runtime kit](../artifacts/cloudlab-2026-12-01/morning/evening/runtime-portable-v2.tar.zst) and [pinned deployment](../artifacts/cloudlab-2026-12-01/pair-329924/stage-host.sh).

## D31 - Describe the sum of the two observed server processes (2026-12-02)

The precision series suggested a practical accounting question. At 64 B the whole-runtime median moved down one tick and the iokernel median moved up one tick. Adding those two medians can give the wrong paired answer. As a secondary diagnostic, add the runtime and iokernel CPU deltas within each trial before comparing variants in the same block and dividing by the validated echo count. Exclude guest thread CPU because the runtime already includes it. Keep whole-runtime CPU, guest event-loop CPU, iokernel CPU and intended-arrival p99 as their previously defined separate outputs. Each host role is read sequentially, so the sum covers two related observation windows and omits other host processes and interrupt work.

The question arose after the precision data were available. Apply the same diagnostic to the complete light, precision and full-grid triplets. This rule precedes main-grid collection. Retain integer tick differences and signed per-echo differences for all three comparisons. Give each setting with five complete blocks one vote for the sign of its median. Preserve incomplete cells. Qualify all inferences by host pair, workload and accounting scope. The six-block optional high-stream study keeps its own prespecified analysis.

## D32 - Repeat explanatory profiles with a fixed runtime sample period (2026-12-02)

Eight original runtime captures at 499 Hz had no same-process sample at or beyond the upper causal bound. All 12 echo cases were attempted. Preserve the original four accepted full-cut profiles and all eight rejected captures. Before the grid, repeat the full set of 12 dedicated middle/high conditions once in the same order, on the same client and production guest binaries, with the same bounds, workloads, host observers and unmodified strict raw-sample reconciler. Set only runtime sampling to one sample per 200,003 user cycles with explicit sample-period recording. The busy iokernel retains 499 Hz. Fixed periods target the sparse intervals of runtime execution. These diagnostic runs remain separate from the primary comparisons. A mock workload on the actual perf version must pass event-attribute, raw/decoded and loss checks before launch. Use a new capture namespace and preserve a disposition for every scheduled case. Each complete triplet can support a matched mechanism description. The grid has priority at its latest feasible start. [Original middle dispositions](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-profile-middle/profile-disposition.json) and [original high dispositions](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-profile-high/profile-disposition.json).

**D32 scheduling amendment, 2026-12-02 at 07:18 New York.** The first operational review found that a stalled profiling transfer could hold up the primary grid. The grid started at its fallback time with all 540 cases frozen. Move the single matched profile repeat after the fifth block's off-node checkpoint. Admit it only if the complete repeat, a bounded exit and at least 30 minutes for boundary tests fit before the 14:20 workload cutoff. The staging preflight and each series have wall-time deadlines. Both hosts must show the expected boot and two consecutive idle observations before another workload begins after an attempted capture. Keep a disposition for every planned diagnostic. [Executed pre-grid operator](../artifacts/cloudlab-2026-12-01/pair-329924/profile-recovery-design/pre-grid/freeze-matrix.py), [primary resource decision](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-grid/resources.json) and [post-grid operator](../artifacts/cloudlab-2026-12-01/pair-329924/run-profile-recovery.py).

## D33 - Report CPU and latency together within each workload (2026-12-02)

At 09:30 New York, the third grid block was running. The longer eight-active study and its unusually slow second 4 KiB direct trial had already been inspected. The lead had seen primary completion, clock and custody counts but had not examined primary treatment contrasts. The proposal asks whether the same workload used less CPU without increasing p99. The separate CPU and p99 sign counts cannot answer that joint question.

For native versus direct and native versus wrapper separately, give each setting with all five valid matched triplets one vote. Cross-tabulate the sign of the median paired CPU difference against the sign of the median paired intended-arrival p99 difference, retaining lower, equal and higher in both dimensions. Report the number with strictly lower CPU and equal or lower p99. Also report how many settings meet both conditions in all five *individual* blocks. Apply this to whole-runtime CPU and guest CPU separately. Preserve incomplete settings and the exact per-block differences. Use the original per-trial measurements and timing-origin sensitivity for interpretation. These are descriptive directions on one host pair. The experiment has no prespecified latency noninferiority margin. This summary changes no trial, timing rule, denominator or primary outcome. [Initial metric definitions](../docs/experiment-plan.md) and [first two completed blocks](../artifacts/cloudlab-2026-12-01/pair-329924/checkpoints/qs-grid-block-2.json).

## D34 - Account for the pause inside one workload block (2026-12-02)

At 10:15 New York the owner paused for laptop travel. The first 326 cases finished in their original order, leaving the wrapper of the 256 registered, 16 active, 4 KiB, 6,000 requests/s triplet in block four to run after reconnection. The native and direct cases of that triplet finished before the pause. The direct command finished 55 minutes 56 seconds before the wrapper command started. On return at 11:12 the lead reverified both boot IDs, the original scheduler process and the exact library and source. Before inspecting any grid treatment contrasts, retain all original observations for the primary comparison and add a diagnostic for the split triplet. For that setting only, report native versus direct, native versus wrapper and wrapper versus direct differences in guest CPU, whole-runtime CPU and intended p99 across the four uninterrupted blocks 1, 2, 3 and 5. Show their medians and ranges beside the five-block estimates. The interrupted block stays in every prespecified primary summary and plot. [Pause and resume record](../artifacts/cloudlab-2026-12-01/pair-329924/owner-pause-20261202T1516Z/).

## D35 - Compare the three implementations at a qualified throughput boundary (2026-12-02)

At 12:37 New York the lead recorded this extension before examining primary-grid treatment contrasts or collecting the supplemental boundary repeats. Both assigned slivers now extend beyond the owner's 20:00 New York end to node work. Keep the frozen primary grid, D32 profiles, D24 direct boundary and D29 stream in their original order. After those experiments, a D24 shape is eligible only when its independently reconstructed lower and adverse direct trials, onset of backlog, achieved throughput, actual-release timing, identical compiled client and three 125% Linux reserve controls satisfy all original D24 criteria. For each eligible payload, prefer the 256-registered/64-active shape, otherwise use its qualified one-active shape. Test the lower and adverse rates, 2 seconds warm and 5 seconds measured, with the original three arms, five complete paired blocks, and seed 12022026. Give the 64 B shape priority in case of insufficient time or storage. Report all attempted arms, achieved throughput, backlog, intended and actual-release p99, guest, runtime and iokernel CPU and complete-block contrasts. Reserve controls at the adverse rate bound the lower-rate comparison. Inspect client timing in every new arm. Any attribution applies to this paired setup. A shape failing D24 remains a measured system limit or a sustainable tested range; leave its comparison uncollected. Save a disposition for each shape. The physical workload cutoff is 19:20 New York; the remaining 40 minutes are reserved for restoration and verified transfer. [Live allocation evidence](../artifacts/cloudlab-2026-12-01/pair-329924/extension-20261202/).

## D36 - Repeat the eight-active precision comparison in a later period (2026-12-02)

After D35, if sufficient resources remain, repeat both D27 precision shapes on the same two hosts, using a fresh queue-verified scheduler, the identical compiled client, 64 registered/eight active sockets, five seconds warm and 172 measured, six complete paired blocks and all six permutations at each size. Lock 1,750 requests/s for 64 B and 6,000 for 4 KiB, with seed 12022026. If only one complete shape fits with the existing archive margin, prioritize 4 KiB because D27 found lower whole-runtime CPU and lower intended-arrival p99 in every native-versus-direct block. This selection is informed by D27. Show the new block differences and clock sensitivities separately, including any reversal; the host pair is the original pair. Keep both initial series and today's attempts. Do not pool them as independent host replications. A live resource check may omit both. The question is whether the observed effect survives a later run period and balanced order.

**Outcome, 2026-12-02.** The allocation allowed both payloads. All six balanced blocks at each size completed before closure. The two periods retain separate estimates. CPU accounting recurred at 4 KiB. The original all-block p99 direction did not recur. [Independent replay](results.md#r025---same-host-temporal-repeat-of-the-precision-comparison-2026-12-02).

## D37 - Compare borrowed payloads against the copied native implementation (2026-12-02)

Use the same runtime ELF, application binary and native TCP inputs. Counterbalance two sizes, immediate and 50 µs delayed release in five blocks. Report primary pairs from original records. Measure memory associated with actual borrowed spans and elapsed holds in separate instrumented runs. Preserve the negative result and each failed fixture. After observing the per-batch penalty freeze a separate per-completed-echo control before its first run. [Frozen treatments](../extensions/borrowed/evaluation.md), [allocator interpretation](../extensions/borrowed/retention.md).

## D38 - Test the upper-load client (2026-12-02)

Keep the original 36-cell grid fixed. Use a global sharded schedule and 125% Linux reference to retest two upper-load bounds. [Original upper-load protocol](../extensions/sharded/protocol.md).

## D39 - Close the original deployment study at a qualified lower bound (2026-12-02)

The eight-worker reference qualified the 160k three-arm comparison. After all 4-KiB direct trials sustained the original upper rate, a separate prespecified ladder qualified 384k/s with a 480k/s reference. Report the tested bound, preserve all raw runs including pacing misses. [Physical closure](../artifacts/extension-2026-12-02/operations/original-physical-finished.json), [final results](tasks/2026-12-02-original-final.md).

## 2026-12-03 — Evaluation order after instructor feedback

Use the archived three-arm echo grid and the long-run CPU denominators to explain the local saving. Show cache throughput and intended-arrival p99 across offered load, marking sender timing failures. Prioritize client qualification, a bracketed cache limit and repeated matched profiles on the next available nodes. Placement replication retains its own protocol. [Feedback, evidence and test order](../report/dec03/remaining-tests.md).

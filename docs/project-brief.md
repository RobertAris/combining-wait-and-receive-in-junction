# Project brief: Junction wait-and-receive

## Source and standing

The original submitted plan is [the proposal PDF](../Proposal/B7_Junction_Research_Proposal_new.pdf),
with an [editable DOCX source](../Proposal/B7_Junction_Research_Proposal_new.docx).
The proposal text has numbered sections 1-7; its document version/date is not
stated. The originals and their 2026-11-03 inspection hashes are recorded in
[provenance](../handoff/provenance.md). The [course guidelines](../CIS7000_project_guidelines.pdf)
govern deliverables. This brief distinguishes proposed requirements from later
decisions and verified progress. The detailed contract is in the
[experiment plan](experiment-plan.md).

The initial project includes the echo API and the high-rate Memcached receive experiment. The follow-up measures placement of unmodified Memcached alongside a compressor. The [current evaluation plan](../report/dec03/remaining-tests.md) records instructor feedback and the next test for each project.

## Submitted research plan

- **Question and contribution (proposal sections 1-3):** Test whether an opt-in,
  native Junction `wait_recv` can reduce server CPU time per completed TCP echo
  request without increasing p99 latency, by combining readiness waiting and a
  copied receive inside the LibOS. An explained negative result is acceptable.
- **Interface and limits (section 3):** One event-loop thread, one reader per
  connected TCP socket, caller-provided buffers, at most eight results, existing
  nonblocking receive with a fixed byte budget, retained readiness for unread
  data, and one original timeout across stale readiness. Report data, EOF, and
  errors; unregister before the owning thread closes a socket. Keep TCP
  processing, scheduling, and sends on existing paths. Test short/fragmented/
  coalesced reads, EAGAIN, timeouts, data before FIN, resets, and removal.
- **Fair comparison (section 4):** Compare tuned level-triggered
  `epoll_wait`/nonblocking `recv` on unmodified Junction, an application wrapper
  with the native result format, and native `wait_recv`. Match batches, buffers,
  byte budget, timeout, framing, sends, hardware, and workload.
- **Evaluation (section 4):** TCP echo requests of 64 bytes and 4 KiB; 64/256
  registered connections independently of 1/16/64 active connections; offered
  load from light load to saturation. Plot p99 latency against offered requests
  per second and server CPU time per completed request. Report network-processing
  CPU separately, throughput, errors, timeouts, and explanatory profiles. Fix
  core allocation/frequency policy, check client headroom, warm up, and repeat
  each setting five times. Timestamp latency from intended arrival.
- **Compute and deliverables (sections 5-7):** Proposed two CloudLab
  `c6525-25g` nodes, with `d6515` fallback, and an estimated 60-80 node-hours
  in 4-8 hour sessions. The 75% tier is a working copied API, correctness tests,
  and a light-load end-to-end comparison with eight active sockets and both
  sizes. The 100% tier adds full sweeps, wrapper, reproducible figures, and
  profiles. Read-only zero-copy spans are a 125% stretch goal. The proposal
  targets measurements by 2026-11-24 and final report, code, raw data, and a
  figure-regeneration script by 2026-12-15. October 8/14/18 targets are
  historical plans, not completion evidence.

## Later decisions and verified progress

The owner confirmed CloudLab as the build/run target and an offline instructor
update page on 2026-11-03 ([D2](../handoff/decisions.md)). The fixed upstream
revision is `306b7d1b428b884c5b5bfe0461459e0570800eea`; inputs are in
[junction.lock.json](../junction.lock.json). The baseline checkout is unchanged.
The owner then authorized writing the native prototype before a Linux baseline
run ([D5-D6](../handoff/decisions.md)); this changes the work order, not the
evaluation requirement. The isolated `wait-recv-v1` worktree and complete patch
implement provisional copied-buffer choices. Ten shared-core sanitizer tests,
ABI/generator checks, and patch reconstruction passed locally as of 2026-11-03
([R001](../handoff/results.md)). On 2026-12-01 both builds ran on CloudLab.
The revised native TCP suite passed 13 cases per run in 15 repeats in each
entry mode. A Linux peer covered the guest's skipped reset-injection case.
The three echo paths passed development checks on TAP. On the separate 25-Gb/s LAN, both entry modes also passed the upstream case and the native suite repeated its 13 passes and one conditional skip. [Linux results](../handoff/results.md#r003---native-tcp-validation-on-cloudlab-2026-12-01).

Three five-block one-node studies completed. Across the two fixed-core studies, native used less guest thread CPU in every block at both sizes. Under counterbalanced order the median savings were 0.093 and 0.163 µs/request. The original 64-byte p99 penalty did not repeat, and the later median change in whole-runtime CPU was zero at both sizes. The physical experiment uses a separate host pair and the as-allocated firmware clock policy. [Counterbalanced results](../handoff/results.md#r010---counterbalanced-light-load-repeat-on-tap-2026-12-01).

The hardware queue-steered light comparison on amd114 and amd117 reached the proposal's 75% tier. Its 30 trials validated 900,000 measured echoes. Median native event-loop CPU fell by 5.84% for 64 B and 2.44% for 4 KiB against direct epoll. Whole-runtime CPU tied at the median. The five paired p99 changes spanned zero at each size. [Results and raw data](../handoff/results.md#r015---hardware-queue-steered-light-load-pilot-2026-12-02).

## Wider evaluation

The two-node data link and initial generator reserve are verified. The wider comparison uses direct-only calibration and faster independent Linux controls to select offered rates. The comparison includes separate guest, runtime and iokernel CPU measurements. The Mac receives per-trial results and a second role copy at phase boundaries. [Current state](../handoff/state.md), [measurement protocol](../benchmark/protocol.md) and [physical data](../artifacts/cloudlab-2026-12-01/pair-329924/).

The longer hardware-queue study validated 19,995,000 measured echoes. At eight active sockets, 4 KiB and 6,000 requests/s, all five matched blocks favored native over direct epoll for whole-runtime CPU and intended-arrival p99. The median reduction was 0.078 µs of runtime CPU per echo. It represented 0.50% of runtime CPU, or 0.043% of the combined measured runtime and polling iokernel CPU. In separate explanatory runs, at most 0.0182% of successful waits returned multiple items. The main-grid schedule covers 36 workloads, three implementations and five matched blocks. [Precision evidence](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-precision/), [accounting denominators](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-precision/cpu-scope-percent.json) and [mechanism audit](../artifacts/cloudlab-2026-12-01/pair-329924/original-mechanism-independent-audit.json).

All 540 main-grid trials completed and validated 40,275,000 measured echoes. Across the 36 workloads, native reduced median event-loop CPU against both direct and wrapper. Against direct epoll, whole-runtime CPU fell in eight settings, tied in 23 and rose in five. Five settings combined lower median whole-runtime CPU with equal or lower median p99. The fixed-period diagnostic series yielded twelve usable profiles, one per variant and selected workload. These results support the copied interface's event-loop benefit on this host pair. [Complete sweep and sensitivity checks](../handoff/results.md#r021---five-block-physical-sweep-across-36-workloads-2026-12-02), [all sweep figures](https://github.com/RobertAris/combining-wait-and-receive-in-junction/blob/junction-original-2026-12-02/output/pdf/wait-recv-grid.pdf) and [separate profile results](../handoff/results.md#r022---fixed-period-runtime-profiles-on-the-original-scheduler-2026-12-02).

## Final physical result (2026-12-02)

The 540 primary trials cover all 36 planned combinations with five paired blocks. Native lowered median guest CPU in all 36 and combined lower whole-runtime CPU with equal or lower intended-arrival p99 in five against direct epoll. The two longer 4-KiB comparisons on this pair found median whole-runtime savings of 0.50% and 0.47%. P99 fell in five of five original blocks and three of six later ones. The supplemental load ladder bounded achieved throughput but could not isolate server saturation. [Full grid](../handoff/results.md#r021---five-block-physical-sweep-across-36-workloads-2026-12-02), [temporal repeat](../handoff/results.md#r025---same-host-temporal-repeat-of-the-precision-comparison-2026-12-02) and [paper](../papers/wait-recv.pdf).

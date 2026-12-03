# Results and evidence

**2026-11-03: no Junction runtime or performance experiment has run.** The
proposal is a hypothesis/plan, not evidence of a speedup. The first portable
correctness validation is recorded below; it does not prove LibOS integration.

## R001 - Portable prototype validation (2026-11-03)

- Question: does the shared ready-queue/deadline policy satisfy the initial
  batching, stale-event, terminal, and timeout invariants?
- Observation: **10 deterministic tests passed** with Apple Clang 21, C++20,
  strict warnings, AddressSanitizer, and UndefinedBehaviorSanitizer on
  Darwin/arm64. The source exercised is the same core included by the native
  backend, not a second epoll/recv implementation.
- C11/C++20 Linux x86_64 public-header syntax and a dispatch generator fixture
  also passed. Patch reconstruction verified all nine source/build file hashes
  and the complete diff hash in a fresh temporary worktree.
- Base: `306b7d1b428b884c5b5bfe0461459e0570800eea`; exact native patch/file hashes:
  [manifest](../patches/junction/wait-recv-v1.json). Commands, compiler, host,
  output, and exit statuses: [evidence](../artifacts/wait-recv-v1/local-validation.json).
- Limits: concrete LibOS backend and twelve real TCP tests are uncompiled/unrun
  on Linux. Reset injection may skip without SO_LINGER support. No latency,
  throughput, CPU savings, or run-to-run performance variation was measured.

Setup/documentation checks stay in session state and are not research results.

## Add an entry when a real result exists

Assign a stable ID (`R001`, then `R002`, ...). Include:

- Date and question; observed outcome, including negative/failed results.
- Exact project/Junction/submodule revision and any uncommitted patch snapshot.
- Variant, configuration, hardware/OS/backend, and producing command/script.
- Raw output, logs, manifest, and analysis/figure paths or durable artifact URL.
- Request/load/connection parameters, warm-up, duration, completed request count,
  errors/timeouts, repetitions, and variation.
- CPU accounting boundaries and latency timing definition.
- Interpretation and limitations separately from the measured numbers.

Use [the experiment plan](../docs/experiment-plan.md#evidence-for-every-run) for
the run-level record. Re-read the source output before reusing a number in a
report or update. A correction gets a new dated entry linked to the old ID;
preserve the original claim and explain why it changed.

## R002 - First Linux build attempts (2026-11-09)

On amd114 (Ubuntu 22.04.2, kernel 5.15.0-198, EPYC 7302P, GCC 12), the pinned
306b7d1 baseline's installer exited zero. Original source verification rejected
official nested patches; a reviewed corrected verifier passed. One Rust 1.82
build failed on smawk's Edition 2024 manifest; one exact Rust 1.99.1 retry failed
on missing userspace-header constants. Both build exit codes were 2.
No native Linux build, TCP runtime test, echo or performance measurement ran.
Exact commands, revisions/dirty state, package/toolchain versions, configuration,
Cargo.lock and raw logs are preserved in the [session archives](../artifacts/cloudlab-2026-11-09/README.md).
These are failed build observations, not a performance result; repetitions and
performance variation are not applicable. Next: resolve header compatibility
while preserving the unmodified baseline and matched variant inputs.

## R003 - Native TCP validation on CloudLab, 2026-12-01

Ubuntu 24.04.5, kernel 6.8.0-149, EPYC 7302P and GCC 13 cleared the
November build blocker. The baseline and original native variant built with
the same Rust 1.99.1, Cargo.lock, 22 recursive dependency trees and fetched
revisions. The baseline upstream TCP smoke and ten shared core tests passed.
All three echo variants returned the expected fragmented and coalesced frames
in one-node TAP trials at 64 bytes and 4 KiB. [Matched inputs](../artifacts/cloudlab-2026-12-01/morning/matched-builds.json)
and [commands, builds and raw results](tasks/2026-12-01-morning.md).

The old LibOS returned 0 when asked to register a demonstrably in-progress
dial. The revised native build returned `-ENOTCONN`, then accepted the same
descriptor after completion. The revised tests also passed on a local
write-shutdown socket with unread peer data and a subsequent FIN. Fifteen
consecutive suite runs in each entry mode passed 13 cases and skipped the
guest reset injector. A separate Linux peer exercised the reset through
the native ABI, returning one `-ECONNRESET` followed by zero records in
both modes. [Failing old control](../artifacts/cloudlab-2026-12-01/morning/evidence/admission/old-runtime-new-tests.log),
[normal repetitions](../artifacts/cloudlab-2026-12-01/morning/evidence/admission/repeat-default.log),
[stack-switching repetitions](../artifacts/cloudlab-2026-12-01/morning/evidence/admission/repeat-stackswitch.log)
and [external reset](../artifacts/cloudlab-2026-12-01/morning/evidence/reset-admission/results.json).

These are correctness and reproducibility results on TAP. CPU savings, p99
latency at load and saturation on a physical server/client pair remain open.

## R004 - Client timing controls and three-variant development runs (2026-12-01)

Each of the nine short Junction/TAP endpoint trials validated all 12 warm-up
and 77 measured replies and completed the H/R and Q/K/EOF barriers. Direct,
wrapper and native each passed both sizes with 64 registered and eight active,
and 64 bytes with 256 registered and 64 active. [Per-trial commands, logs,
CSV and acknowledgments](../artifacts/cloudlab-2026-12-01/morning/evidence/paired-endpoints/).

The first fast-peer control on Linux loopback measured p99 final-byte send lag
above 2 ms at 100 requests/s for both payload sizes. The installed Python
selector rounded positive waits to whole milliseconds. The reviewed spin
client completed three repetitions at each of five loads from 100 to 25,000
requests/s for each size. For 1,000 requests/s, the medians of per-run p99.9
release lag were 1.4 µs at 64 bytes and 1.8 µs at 4 KiB. Each trial used 64
registered and eight active sockets, one second warm-up and two seconds
measured. At 60,000 requests/s both 4-KiB repetitions hit a queue limit
during warm-up. One 64-byte test completed every expected echo at 100,000
offered requests/s but averaged only 72,344 completions/s over its measured
interval. This illustrates the need to retain intended arrivals and actual
elapsed time. [Raw spin control](../artifacts/cloudlab-2026-12-01/morning/evidence/linux-loopback-spin/),
[higher-load controls](../artifacts/cloudlab-2026-12-01/morning/evidence/linux-loopback-headroom/),
[producing driver](../artifacts/cloudlab-2026-12-01/morning/calibration/run-linux-echo.py)
and [summary script](../artifacts/cloudlab-2026-12-01/morning/calibration/summarize-loopback.py).

A two-block TAP integration rehearsal completed all 12 cases with validated
guest and client counts and host receipts. An explicit resume skipped all
12 completed trials after fingerprint checks. [Exact schedule, raw trials
and integration receipt](../artifacts/cloudlab-2026-12-01/morning/studies/paired-tap/).
The dedicated physical data path and the project's CPU/p99 hypothesis still
require the evening pair.

## R005 - Full light-load protocol rehearsal on one-node TAP (2026-12-01)

All 30 unprofiled trials completed at 1,000 intended requests/s with 64
registered and eight active sockets, direct/wrapper/native, both payloads,
five blocks and a 5-second warm-up followed by 30 seconds of measurement.
The client validated 150,000 warm-up and 900,000 measured echoes. Both
endpoints exited zero in every case. All 150 downloaded artifact hashes
and the endpoint counts were verified on the Mac. The physical comparison
requires the evening pair. [Verification](../artifacts/cloudlab-2026-12-01/morning/studies/pilot-dress-tap/integration.json),
[study, commands, source identities and raw runs](../artifacts/cloudlab-2026-12-01/morning/studies/pilot-dress-tap/).

## R006 - Connection matrix and separated profiling windows (2026-12-01)

A one-block, single-node TAP sweep exercised 64 and 256 registered sockets,
1/16/64 active sockets, 64-byte and 4-KiB frames, and 1k/5k/20k offered
requests/s across all three variants. Of 108 attempts, 102 validated. The
six failures all occurred with 4-KiB frames at 20k/s. Each client hit its
256-request per-connection limit during measurement. The failed rows and
raw receipts remain on the Mac. [Schedule and all attempts](../artifacts/cloudlab-2026-12-01/morning/studies/matrix-tap/)
and [local verification](../artifacts/cloudlab-2026-12-01/morning/studies/matrix-tap/integration.json).

In six dedicated profiles at 10k/s, both Linux process captures exited zero
for the guest runtime and iokernel. A separate SSH clock exchange delimited
a strictly interior 11.54–11.81-second interval in each trial. An independent
reader found 564–10,973 interior samples per process/case, evidence on both
sides of every cut and no capture-wide loss/throttle records. The original
profile trial's guest capture exited 143 when its attached command outlived
the guest. The successful repetition followed the guest process to its
natural exit. Keep whole-run CPU/request in the unprofiled study.
[Profile evidence and oracle](../artifacts/cloudlab-2026-12-01/morning/studies/profile-cut-verified/oracle.csv)
and [earlier capture receipts](../artifacts/cloudlab-2026-12-01/morning/studies/profile-cut-tap/profiles/).

## R007 - Diagnose overload and qualify the light-load client (2026-12-01)

The targeted follow-up used three 4-KiB settings from the matrix's high
load failures, all variants and two blocks at 20,000 requests/s. Five of
18 Python trials and four of 18 compiled trials completed. Neither series
had a complete three-variant block. The client recorded 2,754 and 5,265
overload rows respectively. A completed request count alone can conceal
a long drain. In the original matrix a 256-registered, 64-active wrapper
trial completed at 17,775/s against 20,000/s offered, with 674.828-ms
intended-arrival p99 and up to 237 outstanding requests on a connection.
Retain these trials and their failures for diagnosing this development path.
[Python attempts](../artifacts/cloudlab-2026-12-01/morning/analysis/pacer-diagnosis-python/runs.csv),
[compiled attempts](../artifacts/cloudlab-2026-12-01/morning/analysis/pacer-diagnosis-c/runs.csv)
and [matrix rows](../artifacts/cloudlab-2026-12-01/morning/analysis/matrix-tap/runs.csv).

All twelve Linux-loopback controls sustained 1,250/s at 64 bytes or 4 KiB
with eight active of 64 registered and an independent echo worker per active
socket. In each 30-second measured phase the client validated 37,500 replies
and at most one request was outstanding per connection. The six Python
trials' p99 changed by 0.955–1.338 µs when measured from release instead
of intended arrival. The six compiled trials changed by 4.225–7.071 µs.
Only Python met the prespecified timing criterion at both sizes.
[Trial-level evidence](../artifacts/cloudlab-2026-12-01/morning/calibration/paired-ssh-controls/)
and [selection decision](decisions.md#d15---select-the-light-load-generator-from-independent-controls-2026-12-01).

One compiled stress trial validated one million warm-up and four million
measured replies. Replaying its raw rows took 16.43 seconds and 162,168,832
bytes peak resident memory on the Mac. Seven metrics, including intended-
arrival p99 of 65.430 µs and release-origin p99 of 57.959 µs, agreed with an
independent streaming oracle. This exercises the software at its configured
row cap. [Inputs and oracle](../artifacts/cloudlab-2026-12-01/morning/calibration/verify-large-trial.py)
and [comparison receipt](../artifacts/cloudlab-2026-12-01/morning/generator-review/integration.json).

The profile exporter reconciled all twelve process/case summaries against
raw perf record multiplicities and an independent oracle. At 4 KiB the
largest resolved runtime symbol, `softirq_run_locked`, represented
26.7–29.6% of sampled period weight across the variants. In the iokernel
`sched_poll` represented 41.4–42.6%. Runtime unresolved period weight was
25.5–26.4%; symbol percentages include that weight in their denominator.
These are six separate explanations of the TAP setup. [Profile summaries](../artifacts/cloudlab-2026-12-01/morning/studies/profile-cut-verified/profile-summary.csv)
and [independent replay](../artifacts/cloudlab-2026-12-01/morning/profile-reader-review/integration.json).

## R008 - Restored fixed-core light pilot (2026-12-01)

All 30 unprofiled trials passed. Five interleaved blocks at each size, with
64 registered, eight active and 1,000 intended requests/s, validated 150,000
warm-up and 900,000 measured replies. The runtime used one guaranteed
kthread, separate control and dataplane CPUs, fixed 2.4 GHz bounds and
boost disabled. The before/after platform snapshots agree on all recorded
placement and binary fields. The earlier R005 pilot used a different CPU
configuration and has its own figures. [Frozen inputs, platform and raw trials](../artifacts/cloudlab-2026-12-01/morning/studies/restricted-light-tap/).

| Payload | Native minus direct guest CPU, µs/request, median [min, max] | Native minus direct intended-arrival p99, µs, median [min, max] |
|---|---:|---:|
| 64 B | −0.0568 [−0.1125, −0.0350] | +6.384 [+0.366, +8.729] |
| 4 KiB | −0.1142 [−0.2460, −0.1053] | +0.004 [−6.817, +5.999] |

Native consumed less guest thread CPU than direct in every block, but its
64-byte p99 was higher in every block. The 4-KiB p99 changes crossed zero. Direct preceded native in all five
64-byte blocks and twice at 4 KiB. This imbalance leaves a potential
within-block order effect on the small-frame contrasts. One 100-Hz host
tick corresponds to 0.333 µs/request. Host runtime and iokernel CPU are overlapping or separate accounting
scopes. The median host runtime delta was zero at 64 B and −0.333 µs per
request at 4 KiB with a range crossing zero. The physical evaluation remains
open. [Per-run and paired exports with all three variants](../artifacts/cloudlab-2026-12-01/morning/analysis/restricted-light-tap/).

## R009 - Ubuntu 22.04 compatibility and upstream network regression (2026-12-01)

The unmodified Jammy tracing source reproduced all eleven missing header names. An eleven-definition compiler response applied only to that translation unit let both the baseline and revised native trees compile. GCC 12.3, glibc 2.35, the same Cargo.lock, all 22 recursive dependency trees and both fetched dependencies match across variants. The restored toolchain reports GLIBC_2.34 and GLIBCXX_3.4.29 requirements for the host executable. The first build driver exited 127 before bootstrap installed Python. The corrected driver and both logs are retained. [Probe](../artifacts/cloudlab-2026-12-01/morning/compat-jammy/probe-check.json), [build verification](../artifacts/cloudlab-2026-12-01/morning/compat-jammy/compatibility.json) and [commands and raw output](../artifacts/cloudlab-2026-12-01/morning/evidence/jammy-fallback/).

In Jammy userspace on the morning node's 6.8.0-149 kernel, the Noble-built scheduler ran both Jammy-built guests. Baseline TCP passed in both syscall entry modes. The native suite passed 13 and skipped the local reset-injection case in each mode. The original and corrected native reset/admission observations on Noble remain under R003. A cold build of both Caladan kernel modules against the historical Ubuntu 5.15.0-198 headers produced matching vermagic. A running 5.15 kernel still needs validation on a compatible allocation. [Guest argv and four logs](../artifacts/cloudlab-2026-12-01/morning/evidence/jammy-runtime/) and [module build](../artifacts/cloudlab-2026-12-01/morning/evidence/jammy-ga-ksched/).

Five upstream networking executables covered TCP, UDP and Unix-domain stream/datagram behavior. They passed five Linux host controls and ten Junction runs on each Noble variant, split between default and stack-switching entry. All 25 exited zero. The concurrent isolated Jammy build makes these correctness runs unsuitable for timing comparisons. [Execution records and binary hashes](../artifacts/cloudlab-2026-12-01/morning/evidence/upstream-network-regression/) and [checked totals](../artifacts/cloudlab-2026-12-01/morning/verification/upstream-network-regression.json).

The Mac independently checked SHA-256 and zstd integrity for five full build/source trees totaling 11,271,404,903 bytes. A 97,985,866-byte Jammy runtime kit returned from the Mac to a fresh prefix, where five critical launcher/loader/scheduler binaries compared byte-for-byte against the build outputs. [Five full archive receipts](../artifacts/cloudlab-2026-12-01/morning/verification/five-full-build-archives.json) and [Mac-to-Linux restore commands](../artifacts/cloudlab-2026-12-01/morning/compat-jammy/return-archive.log).

## R010 - Counterbalanced light-load repeat on TAP (2026-12-01)

The follow-up used the same restored Noble runtime, CPUs, 2.4 GHz bounds, Python generator, byte budget, offered rate and phase lengths as R008. The planner sampled five different variant orders per payload. Direct preceded native twice for 64 B and three times for 4 KiB. All 30 scheduled trials completed in order and validated 150,000 warm-up and 900,000 measured replies. The recorded platform fields matched before and after. An independent reviewer checked hashes, intended-arrival nearest-rank p99, guest markers and host ticks against the original per-request and server records. [Prospective inputs and raw runs](../artifacts/cloudlab-2026-12-01/morning/studies/counterbalanced-light-tap/) and [paired analysis](../artifacts/cloudlab-2026-12-01/morning/analysis/counterbalanced-light-tap/paired.csv).

Each entry gives the median native-minus-direct difference across five matched blocks, followed by its minimum and maximum. CPU figures are µs per validated measured request. Latency figures are µs.

| Payload | Guest thread CPU | Intended-arrival p99 | Host runtime CPU | Iokernel CPU |
|---|---:|---:|---:|---:|
| 64 B | −0.0930 [−0.0999, −0.0636] | −0.365 [−0.419, +2.117] | 0 [−0.667, +0.333] | 0 [0, +0.333] |
| 4 KiB | −0.1628 [−0.1777, −0.0974] | −0.551 [−1.961, +0.837] | 0 [−0.667, +0.333] | 0 [−0.333, +0.667] |

Guest CPU was lower in every block at both sizes in both fixed-core studies. The uniformly higher 64-byte p99 in R008 did not recur. In R010 p99 fell in four blocks and rose in one at each size. One 100-Hz host tick is 0.333 µs per request at this count. Both series share one node and the later series ran at a different time. Neither explains the cause of the latency shift or establishes whole-server CPU savings on the physical link. [Side-by-side tabulation from both CSVs](../artifacts/cloudlab-2026-12-01/morning/verification/fixed-series-comparison.json), [rerunnable tabulator](../artifacts/cloudlab-2026-12-01/morning/analysis/tabulate-light-series.py) and [paper figures](../report/figures/).

## R011 - Restore the complete Jammy runtime and study clients (2026-12-01)

The Mac-returned Jammy scheduler started in an Ubuntu 22.04.5 chroot with glibc 2.35 on the morning 6.8.0-149 kernel. A read-only empty mount hid the source build prefix. The returned scheduler used the restored mlx5, ibverbs and mana libraries, owned its Unix control socket and held two descriptors for the newly created TAP interface. Both restored runtimes used their own packaged loader and libc paths. Baseline TCP passed in each entry mode. Native passed 13 cases and skipped the local reset injection in each mode. Both the supervised unit and its driver exited zero. The original management interface and default route survived cleanup and the scheduler stopped. [Transfer inputs and unit commands](../artifacts/cloudlab-2026-12-01/morning/compat-jammy/launch-return-qa.py), [raw logs, mapped objects and teardown](../artifacts/cloudlab-2026-12-01/morning/evidence/jammy-returned-runtime/).

A fresh extraction of the 53-member study kit passed its internal hashes. Under Jammy Python 3.10.12, the shipped Linux server passed six fragmentation, coalescing and teardown checks. Python and compiled clients each completed 50 warm-up and 200 measured echoes at both sizes against the shipped server on loopback. All 1,000 raw rows across those four cases had status `ok`. These are endpoint portability checks. The independent 25% client-reserve requirement applies again on the evening pair. [Tool and socket test results](../artifacts/cloudlab-2026-12-01/morning/evidence/jammy-returned-tools/) and [supervised unit exits](../artifacts/cloudlab-2026-12-01/morning/compat-jammy/returned-supervisor.log).

## R012 - Physical path, Linux TCP tests and client reserve (2026-12-01)

The physical pair was amd114 and amd117, two Utah c6525-25g hosts in experiment jahnke-329924. The same restored Noble binaries and freshly built kernel modules passed the upstream TCP case in both entry modes. The native suite passed 13 cases with one conditional SO_LINGER skip in each mode. Direct, wrapper and native each completed a 64-byte and a 4-KiB smoke workload on the assigned mlx5 LAN. Each capture includes frames in both directions and changes in the corresponding hardware counters. All twelve Linux fast-peer trials at 1,250 requests/s passed D14 across two sizes and two engines. D15 selected Python for the 1,000/s pilot before any comparative run. [Build inputs and environment](../artifacts/cloudlab-2026-12-01/pair-329924/), [individual test logs and argv](../artifacts/cloudlab-2026-12-01/pair-329924/mirrors/server/evidence/tcp-replay.4nbO9fhg/), [per-case packet captures](../artifacts/cloudlab-2026-12-01/pair-329924/studies/physical-smoke/path-witness/), [control decisions](../artifacts/cloudlab-2026-12-01/pair-329924/controls/light-reserve/) and [pilot selection](../artifacts/cloudlab-2026-12-01/pair-329924/pilot-selection.json).

## R013 - Dedicated-link five-block light pilot and external reset (2026-12-01)

On the two D21 hosts, direct, wrapper and native each completed all five seed-1112026 counterbalanced blocks with 64 registered, eight active sockets, 64 B and 4 KiB at 1,000 requests/s. Each trial had a five-second warm-up and 30 seconds of measured arrivals. All 150,000 warm-up and 900,000 measured replies validated. The independently qualified Python generator used intended-arrival timestamps. All 30 trials formed complete triplets. The closing copy verified 240 pairs of raw role artifacts across the 12 controls, six smokes and 30 pilot trials. All 540 logical-CPU clock witness pairs produced valid ancillary ratios. [Frozen schedule, raw records and CSV analyses](../artifacts/cloudlab-2026-12-01/pair-329924/studies/physical-pilot/) and [independent transfer reconciliation](../artifacts/cloudlab-2026-12-01/pair-329924/checkpoints/closed-pilot.json).

Median within-block native-minus-direct differences in µs were as follows. CPU uses µs per validated measured request. Parentheses give the observed five-block range.

| Payload | Guest event-loop CPU | Host runtime CPU | Intended-arrival p99 | Iokernel CPU |
|---|---:|---:|---:|---:|
| 64 B | −0.040 (−0.060, −0.036) | −0.333 (−0.333, +0.333) | +1.634 (−10.813, +14.828) | 0.000 (0.000, +0.333) |
| 4 KiB | −0.072 (−0.087, −0.066) | 0.000 (−0.667, +0.667) | −0.054 (−0.689, +1.540) | 0.000 (0.000, 0.000) |

Native used less guest CPU in every paired block. At 64 B the whole-runtime median difference amounts to one accounting tick per 30,000 echoes, with both directions observed. At both sizes p99 also changed in both directions. The observations establish a repeated guest CPU saving and leave the joint whole-runtime CPU and tail-latency claim unresolved at light load. The separate wrapper’s median guest differences were +0.011 and +0.008 µs/request. [All paired contrasts, individual differences and denominators](../artifacts/cloudlab-2026-12-01/pair-329924/studies/physical-pilot/paired-results.json).

After the pilot, the Linux client acknowledged the guest exchange before issuing an abortive close on the physical link. In both default and stack-switching entry modes the revised guest received one data record, one terminal ECONNRESET and zero records on the following wait. Both guests and peers exited zero. This supplies external coverage for the TCP suite’s skipped guest-side reset injector. [Peer and guest commands, evidence and exit status](../artifacts/cloudlab-2026-12-01/pair-329924/reset-checks/1796187024635482000/).

**R013 deployment correction, 2026-12-02.** The guest logs show DirectPath disabled and explicitly warn against performance benchmarks in that mode. R013 documents the physical iokernel-forwarded deployment. It is separate from the main performance evaluation on DirectPath. The independent audit reproduced all 30 case metrics, all 240 copied role artifacts and all 540 ancillary frequency estimates. After 13 exploratory direct probes the lead closed the forwarded sequence. The remaining 43 scheduled entries retain their unattempted disposition. [D23 and queue-steering verification](decisions.md#d23---use-verified-guest-directpath-queues-for-performance-2026-12-02).

## R014 - Verified queue-steering packet path and TCP semantics (2026-12-02)

The same scheduler and mlx5 device served three separately instrumented guests. A probe at the compiled receive-softirq call to `net_rx_one` counted hardware-queue deliveries. A return probe counted successful mlx5 transmits from the same guest process. The direct, wrapper and native guests respectively delivered 857, 921 and 921 receives and completed 619, 683 and 683 transmits. These are diagnostic event counts for the captured guest lifetimes. An earlier receive probe at a function inlined by the compiler returned zero. The first attempt and its disassembly remain available. The operator removed each probe group before timed comparisons. [Per-guest addresses, perf records, return counts and dispositions](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-path-proof-v2/queue-proof/), [first attempt](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-path-proof/), [capture and cleanup commands](../artifacts/cloudlab-2026-12-01/pair-329924/verify-queue-activity.sh).

All six packet smokes passed across three paths and both payloads. On the same queue-steering configuration, the upstream TCP case passed and 13 native tests passed with one conditional reset-injection skip in each entry mode. A separate Linux peer reproduced data followed by exactly one reset and a subsequent empty wait in both modes. Both direct qualification cases achieved the 1,000/s light-load target within 2%. [Six link captures](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-smoke/path-witness/), [four TCP suite logs](../artifacts/cloudlab-2026-12-01/pair-329924/mirrors/server/evidence/tcp-directpath-qs.wSOvpfir/), [external reset outputs](../artifacts/cloudlab-2026-12-01/pair-329924/reset-checks/1796187893350964000/), [direct-load exports](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-light-direct/analysis/), [off-node reconciliation](../artifacts/cloudlab-2026-12-01/pair-329924/checkpoints/closed-qs-readiness.json).

## R015 - Hardware queue-steered light-load pilot (2026-12-02)

All 30 scheduled trials completed on the dedicated pair with 64 registered connections, eight active, five seconds of warm-up and 30 measured seconds at 1,000 requests/s. All 150,000 warm-up and 900,000 measured echoes validated. Every completed guest log identifies the hardware DirectPath queue-steering mode and the assigned mlx5 PCI device. The complete five-block triplets passed raw-file reconciliation. [Trial receipts and source identities](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-pilot/), [30 guest witnesses](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-pilot/directpath-witness/), [second-copy checks](../artifacts/cloudlab-2026-12-01/pair-329924/checkpoints/closed-qs-pilot.json).

| Payload | Event-loop CPU | Whole-runtime CPU | Intended-arrival p99 | Iokernel CPU |
|---|---:|---:|---:|---:|
| 64 B | −0.049 (−0.051, −0.036) | 0.000 (−0.333, 0.000) | −0.482 (−0.765, +1.843) | 0.000 (0.000, +0.333) |
| 4 KiB | −0.052 (−0.069, −0.023) | 0.000 (−0.333, 0.000) | −0.310 (−1.030, +3.706) | 0.000 (0.000, 0.000) |

Entries are median within-block native minus direct differences with the five-block range, in µs for latency and µs per measured echo for CPU. The event-loop saving recurred in every block, with median within-block reductions of 5.84% at 64 B and 2.44% at 4 KiB. At each size whole-runtime CPU tied in three blocks and decreased by one accounting tick in two. The median iokernel change was zero. Native p99 increased in two blocks and decreased in three for each payload. The application wrapper's median guest CPU differences were −0.003 and +0.013 µs/request. This verifies a light-load event-loop saving and leaves the joint whole-runtime and tail-latency hypothesis unresolved. [All block differences, absolute medians and completed denominators](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-pilot/paired-results.json), [canonical per-run export](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-pilot/analysis/runs.csv), [ancillary clock estimates](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-pilot/analysis/clock.csv).

An independent audit recomputed the 29,700th ordered intended-arrival latency in each trial, all guest and Linux process CPU deltas, 20 wrapper/native contrasts, 30 guest path hashes and all 150 mirrored raw files. Achieved rates across 30 cases ranged from 1,000.0291 to 1,000.0311 requests/s. The last separately instrumented guest event preceded the first pilot guest listening marker by 98.597 seconds on server monotonic time. [Trace evidence](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-path-proof-v2/queue-proof/) and [reviewed trial records](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-pilot/runs/).

## R016 - Direct-only calibration and revised client timing controls (2026-12-02)

The original compiled client sustained all seven offered rates from 1,000 to 64,000 requests/s in all eight payload and connection-count combinations. All 56 direct-only trials met D22. At 256 registered sockets its independent light-load reserve failed the D14 release-timing check despite reaching the rate. The Python fallback also failed a 4 KiB, 64-active reserve. D25 preserves both failures and records the client revision. With the revised Linux library, all 12 independent trials at 1,250/s passed across both sizes and one or 64 active sockets, with 256 registered. Moving the p99 clock origin from intended arrival to actual release changed the reported percentile by 0.008–1.636 µs. The revised library gets a fresh direct-only bracket and rate-specific controls before comparative use. [56 original trials](../artifacts/cloudlab-2026-12-01/pair-329924/qs-direct-candidates.json), [original and revised library identities](../artifacts/cloudlab-2026-12-01/pair-329924/client-poll-revision/linux-deployment.json), [four reserve groups](../artifacts/cloudlab-2026-12-01/pair-329924/scheduled-light-qualification.json), [raw controls](../artifacts/cloudlab-2026-12-01/pair-329924/controls/).

The first scheduler's log includes one rate-limited warning about forwarding an IP packet to a DirectPath runtime. The scheduler timestamp is relative to initialization. On its inferred host time the warning falls in the subsequent direct-only calibration, after the light pilot. The line identifies neither the packet nor the guest. The separate guest-specific RX and TX traces establish use of hardware queues in all three variants. The fraction of packets using each path during timing is unknown. [Full scheduler log](../artifacts/cloudlab-2026-12-01/pair-329924/mirrors/server/evidence/scheduler-1796185270626404867.log) and [pinned timestamp and forwarding implementation](../artifacts/cloudlab-2026-12-01/pair-329924/caladan-source/).

The revised calibration also completed 56 of 56 direct-only trials. All seven rungs met D22 in all eight corners. All 56 client receipts match the same revised binary. Achieved throughput ranged from 99.994% to 100.019% of offered rate. Candidate points for each payload were 1,000, 8,000 and 64,000/s before independent reserve checks. At 64 B, the 80,000/s and 40,000/s Linux controls for 64 active sockets failed qualification. The former included a warm-up timeout and the latter's three valid trials exceeded the timing-origin bound. [Frozen candidate ledger](../artifacts/cloudlab-2026-12-01/pair-329924/qs-revised-direct-candidates.json), [reconciled raw copies](../artifacts/cloudlab-2026-12-01/pair-329924/checkpoints/closed-qs-revised-bracket.json), [80,000/s control](../artifacts/cloudlab-2026-12-01/pair-329924/controls/rsv-scheduled-s64-q64000-r256-a64/qualification-64-c-poll-v1.json), [40,000/s control](../artifacts/cloudlab-2026-12-01/pair-329924/controls/rsv-scheduled-s64-q32000-r256-a64/qualification-64-c-poll-v1.json).

## R017 - Independent client qualification and return to the scheduled-poll client (2026-12-02)

The sparse-poll candidate passed both light reference groups. At a candidate 8,000 requests/s it failed independent reserve for both payloads. At 4,000/s it passed for 4 KiB and failed for 64 B. Under the predeclared two-payload rule the physical controller restored the previously qualified scheduled-poll Linux binary and started its refined direct-only bracket. For this binary independent controls already passed for 1,000, 1,500 and 2,000/s in both payload sizes, including the eight-active middle condition. The final offered rates also require direct evidence across the prescribed settings. [Sparse-screen outcomes](../artifacts/cloudlab-2026-12-01/pair-329924/client-sparse/initial-screen.json), [fallback controls](../artifacts/cloudlab-2026-12-01/pair-329924/refinement-controls.log), [treatment identities](../artifacts/cloudlab-2026-12-01/pair-329924/client-sparse/), [direct-only study](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-refined-bracket/).

All 104 trials in the refined direct-only bracket validated. Across the 13 offered rates from 1,000 to 64,000/s, both payload sizes and all four registered/active corners sustained their offered traffic. The achieved rate ranged from 99.995% to 100.019% of target. The two roles' independent off-node copies passed reconciliation. [Complete direct ledger](../artifacts/cloudlab-2026-12-01/pair-329924/qs-refined-direct-candidates.json) and [custody receipt](../artifacts/cloudlab-2026-12-01/pair-329924/checkpoints/closed-qs-refined-bracket.json).

## R018 - Frozen physical comparison rates and confirmations (2026-12-02)

At 05:03 New York, before the three-way precision and main-grid comparisons with the scheduled-poll client, the selector froze 1,000, 1,750 and 3,000 requests/s for 64 B and 1,000, 6,000 and 32,000/s for 4 KiB. All 42 required independent Linux reserve trials for these six points passed. Each point had three 125% runs at each of the two 256-registered extreme active counts. The middle also had three 64-registered/eight-active runs per size. All 12 additional direct-only confirmations at 16 active and both eight-active middle confirmations validated and sustained their target rates. The original and refined direct ladders, rejected controls and closure mirrors remain available. The precision study has 172 measured seconds per trial, 301,000 64 B echoes or 1,032,000 4 KiB echoes, and five matched blocks. [Rate decision](../artifacts/cloudlab-2026-12-01/pair-329924/qs-qualified-physical-rates.json), [16-active validation](../artifacts/cloudlab-2026-12-01/pair-329924/qs-confirm-confirmation.json), [eight-active validation](../artifacts/cloudlab-2026-12-01/pair-329924/qs-confirm-eight-confirmation.json) and [precision schedule](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-precision/study.json).

An independent auditor verified the 42 reserve trials at 14 shapes, rehashed and rederived all 14 direct confirmation traces, and checked the freeze against the first precision launch. In the closest reference trial, 225,000 measured rows reproduced intended and release p99 of 90.991 and 86.652 µs. Their 4.339 µs difference cleared the bound by 0.21055 µs. Twelve light reference trials reused earlier same-ELF evidence with a same-boot route witness. Headroom was tested at the stated control shapes. [Audit with input hashes and timestamps](../artifacts/cloudlab-2026-12-01/pair-329924/selected-rate-independent-audit.json).

## R019 - Longer paired CPU measurements at eight active sockets (2026-12-02)

All 30 uninstrumented precision cases completed on amd114/amd117. Each size and variant had five 172-second trials with 64 registered and eight active sockets. The 64 B rate was 1,750/s and the 4 KiB rate was 6,000/s. All 19,995,000 measured and 581,250 warm-up echoes validated. The native, direct and wrapper guests used the same verified hardware-queue configuration and the same scheduled-poll client. An independent auditor rederived all trial metrics from the raw clocks and matched all 150 independently transferred role artifacts. [Schedule and raw data](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-precision/), [independent audit](../artifacts/cloudlab-2026-12-01/pair-329924/precision-independent-audit.json), [closure](../artifacts/cloudlab-2026-12-01/pair-329924/checkpoints/closed-qs-precision.json).

| Native minus direct, median across five blocks | 64 B | 4 KiB |
|---|---:|---:|
| Guest CPU, µs per echo | −0.04693 | −0.08111 |
| Guest CPU, paired percentage change | −5.648% | −3.784% |
| Whole-runtime CPU, µs per echo | −0.03322 | −0.07752 |
| Iokernel CPU, µs per echo | +0.03322 | 0.00000 |
| Intended-arrival p99, µs | −1.417 | −1.643 |
| Observed p99 differences, µs | −7.670 to +0.302 | −34.271 to −0.469 |

Guest CPU fell in all five blocks per size. At 4 KiB whole-runtime CPU fell by 1, 13, 21, 8 and 6 Linux ticks. All five p99 differences favored native at this size. At 64 B whole-runtime CPU fell in four blocks and rose in one. One 10-ms tick corresponds to 0.03322 µs/echo at 64 B and 0.00969 at 4 KiB. Native also used less guest CPU than the application wrapper in all ten comparisons, with medians of −0.05704 and −0.08370 µs/echo. Compared with the wrapper, whole-runtime CPU fell in all five 4 KiB blocks. [Direct and wrapper comparisons](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-precision/paired-results.json), [native minus wrapper](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-precision/native-minus-wrapper.json).

One of 30 measured traces exceeded the timing-origin bound. The 64 B block-five wrapper p99 moved by 4.531 µs when timing began at release. That block's native-minus-wrapper p99 changed sign. All six contrast-by-size medians retained their sign. A retrospective sum of the two separately observed host processes had median native-minus-direct differences of −1 and −8 ticks. The process reads occur sequentially. These outcomes describe this physical pair at the two specified loads. [Clock-origin sensitivity](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-precision/timing-sensitivity.json) and [accounting decision](decisions.md#d31---describe-the-sum-of-the-two-observed-server-processes-2026-12-02).

A denominator check of the longer 4 KiB precision runs gives a median native saving of 3.784% of direct guest CPU, 0.504% of direct whole-runtime CPU and 0.0426% of the two observed processes' combined CPU. The corresponding 64 B savings were 5.648%, 0.420% and 0.0057%. Each percentage uses its own same-block direct denominator. The combined change matches the independently calculated within-block process-tick sum. [Reproduction command source](../artifacts/cloudlab-2026-12-01/pair-329924/precision-cpu-scale.py) and [all signed percentages](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-precision/cpu-scope-percent.json).

## R020 - Calls, returned batch sizes and original runtime profiles (2026-12-02)

Twelve instrumented echo trials counted application waits and explicit receives, including warm-up. A separate 12 runs used the regular application and sampled both processes at 499 Hz. Each series validated 641,250 warm-up and 1,539,000 measured echoes. The independent audit rederived the counters, both deployed ELF symbol catalogs, all four accepted full-window profiles and all eight missing-upper-sample dispositions. It also checked 288 mirrored profile files. [Exact numerators and denominators](../artifacts/cloudlab-2026-12-01/pair-329924/original-mechanism-independent-audit.json) and [offline replay and original dispositions](../artifacts/cloudlab-2026-12-01/pair-329924/diagnostic-replays/20261202T121615832103Z/dispositions.json).

At 4 KiB, 256 registered sockets, 64 active and 32,000 requests/s, direct epoll used 2.4050 application calls per completed echo, the wrapper 2.2609 and native 1.2041. Across all 12 runs at most 0.0182% of successful returns contained multiple items. Direct and wrapper count ready descriptors, native counts delivered records. The observed reduction in calls can occur when nearly every return contains one item. Timed CPU comparisons use the regular binary.

The three high-rate 4 KiB profiles attributed 21.16%, 20.71% and 20.67% of recorded interior runtime cycle periods to unambiguous Caladan network function bodies in the deployed direct, wrapper and native binaries. Unknown leaves accounted for 29.7–31.3%. The most frequent named network function by period was TCP receive processing in all three. There is one profile per condition. Sampled periods describe functions executed and do not give a separate number of CPU seconds. Middle-rate 64 B direct alone had full coverage (2.71% attributed, 5.03% unknown). Eight other runtime profiles lacked an upper sample by 0.162–2.087 s. No loss or throttling records were observed. D32 preserves each original outcome.

## R021 - Five-block physical sweep across 36 workloads (2026-12-02)

**Measured.** All 540 uninstrumented trials and 180 matched triplets validated on amd114 and amd117, using the same scheduler PID and scheduled-poll Linux client. They completed 40,275,000 measured and 20,137,500 warm-up echoes. All 2,700 role/primary file pairs matched. Each payload used its selected three rates, two registration counts and three active counts, with five seconds warm and ten measured per trial. The independent raw reader reproduced 540 canonical trial rows, 360 paired contrasts, 108 variant-by-setting summaries, the process CPU, clock-origin, native–wrapper and joint summaries. [Frozen schedule and all primary data](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-grid/), [fifth-block file reconciliation](../artifacts/cloudlab-2026-12-01/pair-329924/checkpoints/qs-grid-block-5.json), [independent audit](../artifacts/cloudlab-2026-12-01/pair-329924/grid-independent-audit/final/) and [four-page figure](https://github.com/RobertAris/combining-wait-and-receive-in-junction/blob/junction-original-2026-12-02/output/pdf/wait-recv-grid.pdf).

| Workload median, lower / equal / higher | Native vs direct | Native vs wrapper |
|---|---:|---:|
| Guest CPU per echo | 36 / 0 / 0 | 36 / 0 / 0 |
| Whole-runtime CPU per echo | 8 / 23 / 5 | 10 / 21 / 5 |
| Iokernel CPU per echo | 0 / 36 / 0 | 1 / 34 / 1 |
| Runtime plus iokernel CPU per echo | 9 / 22 / 5 | 12 / 18 / 6 |
| Intended-arrival p99 | 19 / 0 / 17 | 20 / 0 / 16 |

Native's median guest savings across workloads ranged from 0.0304 to 0.0756 µs/echo against direct (1.52–5.74%) and from 0.0382 to 0.1045 µs/echo against the wrapper. Lower median whole-runtime CPU and equal/lower median p99 occurred in five workloads against each comparator, with zero workloads meeting both conditions in every block. With guest CPU the corresponding totals were 19/36 and 20/36, with 1/36 and 4/36 meeting both conditions in every block. Native versus direct p99 differences had both signs across the five blocks in 35 of 36 settings. The largest adverse workload median was +170.632 µs (4 KiB, 64 registered, one active, 32,000/s) with −113.1 to +201.5 µs across blocks. [All 36 joint outcomes](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-grid/joint-cpu-latency.json) and [paired estimates](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-grid/paired-results.json).

**Sensitivity and interpretation.** 507/540 runs met the client timing-origin bound, exactly 169/180 per arm. Starting at actual release reversed the median p99 direction in 2/36 native–direct and 3/36 native–wrapper settings. The D34 four-block sensitivity at the single interrupted triplet retained all three guest and p99 directions. Whole-runtime native–direct and native–wrapper changed from a tie to −0.0833 and −0.1667 µs/echo. Short process-tick windows and one host pair constrain the interpretation. The sweep supports an event-loop saving across the tested conditions. A general whole-server CPU saving at preserved p99 was not established. [Clock sensitivity](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-grid/timing-sensitivity.json) and [D34 design](decisions.md#d34---account-for-the-pause-inside-one-workload-block-2026-12-02).

## R022 - Fixed-period runtime profiles on the original scheduler (2026-12-02)

The independent raw audit accepted all twelve fixed-period captures on amd114, scheduler PID 244320. Each capture bracketed its timed interval and matched its guest and iokernel processes, ELF files and role copies. The runtime used 200,003 user cycles per sample and the iokernel used 499 Hz. At 4 KiB and 6,000 requests/s with eight active sockets, named Caladan network functions accounted for 21.04%, 20.05% and 15.00% of the recorded interior runtime periods for direct epoll, wrapper and native. At 32,000/s with 64 active sockets the shares were 19.67%, 19.90% and 19.32%, with 30.29–30.83% of periods unresolved. At 64 B the corresponding shares were 12.62%, 11.58% and 10.20% at the middle rate and 13.16%, 13.15% and 11.92% at the high rate. Each cell contains one capture. Differences between shares cannot determine the absolute networking time saved. The earlier frequency-sampled series remains separately recorded in R020. [Raw profile collection](../artifacts/cloudlab-2026-12-01/pair-329924/profile-period-recovery.json) and [independent audit, denominators and binary identities](../artifacts/cloudlab-2026-12-01/pair-329924/profile-period-independent-audit/receipt.json).

## R023 - Upper load range and saturation attribution (2026-12-02)

Direct epoll ran 23 supplemental attempts on the same hosts with a fresh, hardware-queue-verified scheduler. Twenty validated 13,440,000 measured echoes. Three ended during warm-up. The independent audit rederived all four shape decisions and all nine Linux reference trials. The Mac verified 115 direct and 45 control file pairs. Seven controls completed and two failed. Each reference set had three trials at 125% of the adverse direct rate, with two seconds warm and five measured. [Current route, two-sided trials and controls](../artifacts/cloudlab-2026-12-01/pair-329924/boundary-with-reserve.json), [independent raw audit](../artifacts/cloudlab-2026-12-01/pair-329924/boundary-independent-audit/d24-closed/boundary-closed-audit.json) and [code, schedules, raw receipts and custody hashes](../artifacts/cloudlab-2026-12-01/pair-329924/boundary-independent-audit/d24-closed/lead-corroboration.json).

| Payload and active sockets, 256 registered | Highest sustained or lower rung | First adverse rung | What constrained attribution |
|---|---:|---:|---|
| 64 B, 64 active | 128,000/s | 192,000/s | All three adverse observations achieved 140,163–155,252/s and accumulated backlog for three consecutive interior seconds. All six lower/adverse direct observations missed release timing. All three 240,000/s Linux controls missed rate and timing. |
| 4 KiB, 64 active | 96,000/s | 128,000/s | Adverse observations achieved 115,301–120,505/s with repeated backlog growth. All six direct observations missed release timing. One 160,000/s control failed and the other two missed rate and timing. |
| 64 B, one active | 256,000/s | No adverse rung in range | The last exploratory trial achieved 255,985/s. Its change in p99 from moving the timing origin to actual release was 77.439 µs against a 49.215 µs allowance. |
| 4 KiB, one active | 96,000/s | 128,000/s | All three adverse trials failed warm-up and produced zero measured echoes. The first lower observation missed the timing bound. One reference trial failed and two passed at 160,000/s. |

None of the four shapes met the prespecified requirements to attribute a throughput boundary to the server. A failed reference trial also lacks complete validated client-binary evidence for a three-trial identity claim. The preserved direct trials describe the end-to-end limit with this client, workload and host pair. The optional three-arm comparison at a *server-attributed* boundary consequently has no qualifying shape. [Qualification decisions for every candidate](../artifacts/cloudlab-2026-12-01/pair-329924/boundary-independent-audit/d24-closed/lead-corroboration.json).

## R024 - One active stream at 64,000 requests/s (2026-12-02)

All 18 trials validated their 128,000 warm-up and 320,000 measured 64-byte echoes, for 5,760,000 measured echoes across six matched triplets. With 256 registered sockets and one active, achieved throughput ranged from 63,995.831 to 63,997.641 requests/s. All trials passed the release-time bound. Interior seconds contained 63,996–64,004 actual releases, 63,993–64,007 final writes and 63,943–64,042 completions. Across trials, the 99th percentile of writes per millisecond ranged from 67 to 69, with maxima of 70–155. This is one host pair and one preselected stream. [Workload selection](../artifacts/cloudlab-2026-12-01/pair-329924/high-stream-selection.json), [raw trials and hardware configuration](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-high-one-stream/) and [replay instructions](../artifacts/cloudlab-2026-12-01/pair-329924/boundary-independent-audit/d29-closed/).

| Median paired difference | Guest CPU (µs/echo) | Runtime CPU (µs/echo) | Iokernel CPU (µs/echo) | Intended / release / final-write p99 (µs) |
|---|---:|---:|---:|---:|
| Native − direct | −0.04022 | −0.01563 | 0 | −1.940 / −0.621 / −1.073 |
| Native − wrapper | −0.04954 | −0.04688 | 0 | +3.115 / −0.045 / +0.286 |
| Wrapper − direct | +0.00927 | +0.01563 | 0 | −2.750 / −0.511 / −0.992 |

Against direct, native guest CPU fell in five of six blocks (range −0.05112 to +0.00686 µs/echo). Runtime CPU fell in three, tied in two and rose in one. Intended p99 fell in four, while release-origin p99 fell in six. Against the wrapper, guest CPU fell in all six and intended p99 rose in four. All six orders occurred once. Independent raw rederivation agreed with all seven canonical metrics for every paired block and all dispatch and histogram bins. Custody covered 90 trial objects and 15 proof objects. [Every block and three contrasts](../artifacts/cloudlab-2026-12-01/pair-329924/high-stream-replays/20261202T195949428669Z/result.json) and [independent receipt](../artifacts/cloudlab-2026-12-01/pair-329924/boundary-independent-audit/d29-closed/high-stream-closed-audit.json).

## R025 - Same-host temporal repeat of the precision comparison (2026-12-02)

All 36 trials completed across six blocks per payload on amd114/amd117. Each block used all three implementations. Each of the six orders appeared once per payload. The two boots and compiled client matched R019, with a fresh hardware-verified scheduler. All 697,500 warm-up and 23,994,000 measured echoes validated. The independent reader verified 180 raw file pairs, all canonical tables and all 648 clock rows. The intended-to-release and final-write timing check passed in 33/36 trials. The three excursions, all at 4 KiB, remain in the primary analysis. [Admission and resource election](../artifacts/cloudlab-2026-12-01/pair-329924/extension-20261202/followup-admission.json), [frozen schedule](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-precision-repeat/study.json) and [independent final receipt](../artifacts/cloudlab-2026-12-01/pair-329924/precision-repeat-independent-audit/final-receipt.json).

| Payload and rate | Contrast | Guest CPU Δ, µs/echo | Whole-runtime CPU Δ, µs/echo | Intended p99 Δ, µs | Blocks with lower runtime CPU and p99 no higher |
|---|---|---:|---:|---:|---:|
| 64 B, 1,750/s | Native − direct | −0.04601 | −0.03322 | −1.298 | 3/6 |
| | Native − wrapper | −0.04719 | −0.03322 | −0.171 | 3/6 |
| | Wrapper − direct | +0.00173 | 0 | −1.2895 | 0/6 |
| 4 KiB, 6,000/s | Native − direct | −0.07790 | −0.07267 | +0.014 | 3/6 |
| | Native − wrapper | −0.09183 | −0.07752 | +4.6675 | 2/6 |
| | Wrapper − direct | +0.01116 | −0.00969 | −2.1695 | 2/6 |

Entries are medians of paired differences. At 4 KiB, native saved whole-runtime CPU against direct in five blocks, spanning −0.262 to +0.039 µs/echo. Both periods gave a median combined runtime-plus-iokernel CPU saving near 0.043%. At the intended-arrival origin the original native−direct p99 was lower in five of five blocks (median −1.643 µs). In the later period it was lower in three and higher in three (−1.965 to +13.272 µs). The later native−wrapper and wrapper−direct median p99 differences changed direction when measured from actual release (−0.155 and +0.332 µs) or final write (−0.146 and +0.296 µs). The intended-arrival clock remains primary. The two periods share a host pair and have separate block estimates. [Every run](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-precision-repeat/analysis/runs.csv), [all contrasts and ranges](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-precision-repeat/precision-replication.json), [percentage denominators](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-precision-repeat/cpu-scope-percent.json) and [two-period figure](../report/figures/qs-precision-repeat-periods.pdf).

## R026 - Read-only spans and delayed release (2026-12-02)

The corrected physical fixture passed both guest entry modes, including an externally generated reset with a pending borrowed view. The successful original stretch test retained byte stability until release and delivered the one-shot terminal error. The earlier POLLERR witness failure is preserved. In 40 primary trials, 400,000 measured echoes completed. Borrowed guest CPU increased in all 20 matched pairs. At 4 KiB and 50 µs requested per data batch, median paired changes were +0.9273 µs guest CPU/echo, +13 µs runtime CPU/echo and +164.049 µs intended p99. The separate 40-trial diagnostic recorded 120,000 measured echoes, three borrowed batches per 4-KiB echo, and at most one 1,792-byte normal RX slot per outstanding batch. [Correctness](../artifacts/extension-2026-12-02/correctness/borrow-1796254853388447000/results.json), [primary pairs](../artifacts/extension-2026-12-02/stretch-light-dec02/analysis/paired.csv), [retention and hold duration](../artifacts/extension-2026-12-02/stretch-retention-dec02/analysis/diagnostic-trials.csv).

## R027 - Hold duration matched per completed echo (2026-12-02)

Both variants held once per echoed frame across 20 additional trials and 200,000 measured echoes. At 4 KiB the five paired borrowed-minus-copied medians were +0.4503 µs guest CPU, +1 µs runtime CPU and −2.286 µs intended p99, with three p99 differences below zero. The five differences spanned −8.638 to +14.332 µs. The per-batch and per-frame experiments ran in separate periods. [Paired data](../artifacts/extension-2026-12-02/stretch-frame-dec02/analysis/paired.csv).

## R028 - Multicore client qualifies the high-load comparison (2026-12-02)

All 15 trials at 160,000 4-KiB echoes/s passed. Native saved a median 0.0250 µs runtime CPU per echo against direct, and 0.0375 µs against the wrapper. Intended p99 differences were +7.334 and +17.985 µs respectively. Direct sustained 384,000/s three times. Linux sustained 480,000/s with timely releases three times. No qualifying server throughput failure was observed. The 52-trial offline replay checks every classified row and each remote file digest. [Final record](tasks/2026-12-02-original-final.md).

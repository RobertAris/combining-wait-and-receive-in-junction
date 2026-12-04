# Experiment plan and implementation contract

Recorded **2026-11-03** from the local research proposal and course guidelines.
This is intended behavior and planned evaluation, not an implementation report.
Changes need a dated reason in [decisions](../handoff/decisions.md). The [2026-12-03 feedback and remaining tests](../report/dec03/remaining-tests.md) give the current evaluation order.

## Question and falsification

Does combining readiness waiting and receive inside Junction save server CPU
time per completed TCP echo request without increasing p99 latency?

The hypothesis is unsupported if the native operation saves no CPU beyond
between-run variation, or if its saving comes with higher p99 latency. Profile
readiness handling, copying, and TCP processing to explain the outcome. Honest,
explained negative results are acceptable.

## Copied-buffer interface

- Opt-in native `wait_recv` inside the LibOS.
- One event-loop thread registers a fixed set of connected TCP sockets and a
  caller-owned receive buffer for each socket.
- Wait for data, EOF, or error; return up to **eight** result records identifying
  the connection and bytes copied, or EOF/error status.
- Never wait to fill the batch. Reuse existing nonblocking receive logic and a
  fixed byte budget per socket. Keep unread bytes ready for future calls.
- Skip stale readiness without restarting the original timeout. Timeout returns
  zero records. Specify the exact deadline/clock/error rules before coding.
- One reader per socket; the owning thread closes it after unregistering.
- Keep TCP processing, scheduling, and response sending on existing paths.

The [first prototype](wait-recv-v1.md) now makes provisional choices for API/
registration/result layout, buffer lifetime, caller-selected byte budget, FIFO
batch deferral, microsecond deadlines, and error mapping. They are implemented
and were exercised on Linux on 2026-12-01. The project's
[TCP validation](../handoff/results.md#r003---native-tcp-validation-on-cloudlab-2026-12-01)
records the tested cases and remaining caller assumptions. Instructor review
of the provisional design remains open. [Design questions](josh-meeting-2026-11-03.md).

## Correctness before performance

Exercise the copied API and equivalent comparison behavior for:

| Case | Property to demonstrate |
|---|---|
| Short reads | Byte counts are correct; no fabricated full response |
| Fragmented requests | TCP stream framing survives split arrivals |
| Coalesced requests | Multiple requests in a read are framed correctly |
| `EAGAIN` / stale readiness | No spurious data record; deadline does not reset |
| Timeouts | No-ready call returns zero at the defined deadline |
| Data followed by FIN | Pending bytes are delivered before EOF |
| Reset/error | Error status follows the chosen documented mapping |
| Unregister before close | No stale connection/buffer use after removal |
| More than a batch / byte budget | Bounded work, no waiting to fill, unread bytes stay ready |

Use existing upstream test conventions where possible. TUN/TAP can support
development/correctness work; performance comparisons need the fixed intended
backend. A test pass proves only the cases/environment actually exercised.

## Three comparison variants

| Variant | Role |
|---|---|
| Tuned level-triggered epoll + nonblocking recv on unmodified Junction | Primary baseline |
| Ordinary epoll + recv wrapper returning the native result format | Control for interface packaging/batching |
| Native copied `wait_recv` | Integration inside the LibOS |

Match batch limit, buffers, byte budget, timeout rules, stream framing, and
sends in all variants. Match hardware, NIC/backend, core allocation, frequency
policy, compiler/build mode, workload, and measurement boundaries. Record
baseline tuning and freeze it before interpreting the native comparison.
Unmodified Junction and the modified tree must share the same upstream base.

## Workload and metrics

- TCP echo with **64-byte** and **4-KiB** requests.
- Independently vary registered connections (**64, 256**) and active connections
  (**1, 16, 64**). Sweep offered requests/s from light load to saturation.
- Primary figure: **p99 latency vs offered requests/s**.
- Second figure: **server CPU time per completed request**. Define which
  threads/processes/cores are included; report network-processing/iokernel CPU
  separately and explain any overlap or unaccounted work.
- Also retain achieved throughput, errors, timeouts, request counts, and profiles.
- Fix core allocation and frequency policy. Verify client headroom rather than
  attributing a client bottleneck to the server.
- Warm up, then repeat each setting **five times**. Retain per-run values and
  report variation; state how repetitions/latencies are summarized.
- Measure latency from **intended request arrival time**, so client scheduling
  delays/overload remain visible. Document the generator and clock method.

The offered-load points, generator, warm-up/measurement durations, framing,
client validation, and saturation criterion are still to be selected and logged.
Record failed runs and reasons for any exclusion alongside the raw evidence.

**2026-12-01 implementation decision.** The [pilot protocol](../benchmark/protocol.md)
now fixes framing, open-loop intended-arrival timestamps, all-socket setup and
teardown, clock scopes, 5-second warm-up, 30-second measurement and five paired
repetitions. Calibrate offered loads on the direct baseline for each payload
before comparing variants on the physical pair. Keep the measured rate and
client scheduling evidence from calibration. The [study layout](../benchmark/study-layout.md)
defines raw outputs and pairing.

## Scope and resource budget

| Tier | Outcome |
|---|---|
| 75% | Working copied API and correctness tests; end-to-end comparison with eight active sockets, both request sizes, light load, CPU cost and p99 |
| 100% | Complete sweeps and wrapper comparison; reproducible figures and explanatory profiles |
| 125% | Read-only payload spans with explicit release; retain buffers/receive-window credits until release, one outstanding batch, fixed byte cap; measure CPU, retained memory, and delayed-release p99 |

Proposal budget: two CloudLab `c6525-25g` nodes (server/client), **60-80 node-hours**
in **4-8 hour** sessions; `d6515` fallback. These are planning estimates, not
measured consumption or a reservation. Recheck hardware/backend compatibility
and availability. Keep hardware fixed across comparisons; record any deviation.

Protect the 75% result before pursuing the full matrix or zero-copy. The 75%
eight-active-socket case is intentionally narrower than the full sweep.

## Evidence for every run

Keep a durable run directory or equivalent artifact containing:

- Unique run ID/date, variant, exact commands, exit statuses, and stdout/stderr.
- This project's revision and Junction/submodule revisions; dirty diff/patch
  snapshot if used; build options/toolchain and dependency versions.
- OS/kernel, CPU/core allocation, frequency policy, NIC/firmware/backend,
  topology, and non-secret machine configuration.
- Workload config, registered/active counts, payload, load, seed if applicable,
  warm-up, duration, timeout/batch/buffer/byte-budget values.
- Raw latency/arrival/completion evidence, CPU counters/accounting boundaries,
  request/error/timeout counts, and profiles where collected.
- Analysis commands/scripts, dependencies, summary outputs, and figure paths.
- Repetition identity and any invalidity/exclusion, with a reason.

Raw evidence must survive CloudLab experiment expiry. Avoid recording credentials
or private SSH material. Index results in [handoff/results.md](../handoff/results.md)
and origins/checksums in [provenance](../handoff/provenance.md).

## Schedule and final artifact

Original proposal milestones were **2026-10-08**, **2026-10-14**, and
**2026-10-18**. Their completion is unverified here; replan from the current
state. The proposal targets finishing measurements on **2026-11-24**.

Course final artifacts are due **2026-12-15**: roughly six-page workshop-style
report excluding references, code, and one documented way to regenerate every
figure from raw data. The proposal also commits to raw-data submission. Preserve
the data inventory, exact code/configurations, and analysis environment so figure
generation needs no new benchmark run.

The 2026-12-01 morning development session verified explicit three-core
placement and the guest/runtime/iokernel accounting pipeline. The optional
compiled load generator preserves the original wire contract and arrival
grid with a larger phase limit. Select the physical generator using
independent server/client capacity controls, retain its identity and library
hash, and freeze it before treatment comparisons. [Placement and generator
decisions](../handoff/decisions.md#d13---fix-cpu-placement-before-physical-calibration-2026-12-01).

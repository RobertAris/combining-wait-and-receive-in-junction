# Combining Wait and Receive in Junction

**Final project, 2026-12-02.** [Paper](output/pdf/wait-recv-final.pdf), [presentation](output/pdf/wait-recv-presentation-final.pdf), [proposal tier audit](handoff/tasks/2026-12-02-original-final.md), [portable release](artifacts/release-junction-final-2026-12-02/README.md).

CIS 7000, Operating Systems for Datacenters, Fall 2026. Instructor: **Josh Fried**.
Project owner: Robert Jahnke. Kind 3 (build or extend), following seed B7.

## Research question

Can an opt-in native `wait_recv` operation in Junction reduce server CPU cost
without increasing p99 latency in a TCP echo service? The proposal combines
readiness waiting and copied receive inside the LibOS, then compares it with a
tuned level-triggered `epoll_wait` / nonblocking `recv` loop and an application
wrapper with the same result format. A negative result is useful if explained.

The initial scope is one event-loop thread, one reader per connected socket,
caller-provided buffers, and batches of at most eight records. TCP processing,
scheduling, and response sends retain their existing mechanisms. Zero-copy
payload spans are a stretch goal. The precise proposal contract, correctness
cases, and fair-comparison rules are in [the experiment plan](docs/experiment-plan.md).

## Current status

**2026-12-02.** The copied-buffer API works on CloudLab. The unchanged Junction baseline is pinned at `306b7d1b428b884c5b5bfe0461459e0570800eea`. A separate nine-file patch contains the native implementation and its tests. Ten portable queue/deadline tests passed with sanitizers. On Linux, the native TCP suite passed 13 cases in each entry mode. A separate Linux peer exercised the conditional reset case. [Implementation and source pin](docs/wait-recv-v1.md), [build procedure](docs/build.md) and [complete patch](patches/junction/wait-recv-v1.patch).

At 1,000 requests/s on two physical hosts with hardware queue steering, native used less guest CPU in each of five paired comparisons at both payload sizes. The median reduction against direct epoll was 5.84% for 64 B and 2.44% for 4 KiB. The whole-runtime median difference was zero at both sizes. Tail latency moved in both directions. All 900,000 measured echoes validated. [Per-block results](artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-pilot/paired-results.json) and [CPU accounting and independent verification](handoff/results.md#r015---hardware-queue-steered-light-load-pilot-2026-12-02).

In two periods of 172-second trials at 4 KiB, eight active sockets and 6,000 requests/s, the median whole-runtime CPU saving against direct epoll was 0.078 and 0.073 µs per echo. Including the polling iokernel, the median reduction was about 0.043% in each period. Intended-arrival p99 was lower in all five original blocks. In the later period it was lower in three of six, with a median difference of +0.014 µs. Both periods used the same two hosts. [Original longer trials](handoff/results.md#r019---longer-paired-cpu-measurements-at-eight-active-sockets-2026-12-02) and [temporal comparison](handoff/results.md#r025---same-host-temporal-repeat-of-the-precision-comparison-2026-12-02).

Across the full 540-trial sweep, native saved 1.52–5.74% of event-loop CPU relative to direct epoll in the 36 workloads. It also used less event-loop CPU than the application wrapper in every workload. Whole-runtime CPU fell in eight settings against direct epoll, tied in 23 and rose in five. Five settings combined a whole-runtime reduction with equal or lower p99 against direct epoll. All 40,275,000 measured echoes validated. [Full results and limitations](handoff/results.md#r021---five-block-physical-sweep-across-36-workloads-2026-12-02), [sweep figures](output/pdf/wait-recv-grid.pdf), [paper](output/pdf/wait-recv.pdf) and [data and restoration instructions](artifacts/release-junction-final-2026-12-02/README.md).

Start with [ONBOARD.md](ONBOARD.md) and [handoff/INDEX.md](handoff/INDEX.md).
The [project brief](docs/project-brief.md) reconciles the submitted plan with
later decisions and verified progress. [AGENTS.md](AGENTS.md) contains project
instructions; [.ai-lab/project.json](.ai-lab/project.json) maps AI Lab to the
existing shared handoff.

## Repository map

| Path | Purpose |
|---|---|
| `Proposal/B7_Junction_Research_Proposal_new.pdf` | Original research proposal |
| `Proposal/B7_Junction_Research_Proposal_new.docx` | Editable proposal source |
| `CIS7000_project_guidelines.pdf` | Course requirements and project seeds |
| [AGENTS.md](AGENTS.md) | Persistent project guidance |
| [docs/project-brief.md](docs/project-brief.md) | Proposal basis, later decisions, and current evidence |
| [.ai-lab/project.json](.ai-lab/project.json) | AI Lab context and canonical handoff mapping |
| [ONBOARD.md](ONBOARD.md) | New contributor/chat and CloudLab startup |
| [codex_workflow.md](codex_workflow.md) | Setup, session handoff, and reporting workflow |
| [handoff/](handoff/INDEX.md) | State, decisions, procedures, results, questions, and provenance |
| [docs/experiment-plan.md](docs/experiment-plan.md) | Scope, evaluation, and evidence requirements |
| [docs/build.md](docs/build.md) | Fixed-source build procedure and current verification status |
| [junction.lock.json](junction.lock.json) | Junction, direct dependency, and patch-set pins |
| `vendor/junction/` | Ignored, reconstructible upstream checkout for inspection |
| `scripts/` | Checkout, logged build, source validation, and evidence collection |
| [docs/wait-recv-v1.md](docs/wait-recv-v1.md) | Prototype API, implementation, scope, and validation |
| [docs/josh-meeting-2026-11-03.md](docs/josh-meeting-2026-11-03.md) | Prioritized design questions for Josh Fried |
| `patches/junction/` | Complete native prototype patch and source hashes |
| `artifacts/wait-recv-v1/` | Local test/ABI/patch reconstruction evidence |
| [updates/](updates/README.md) | Offline progress page for Josh Fried |

The initial upstream source is a separate pinned checkout. Native changes live
in the [copied implementation patch](patches/junction/wait-recv-v1.patch). The
[borrowed-buffer implementation](extensions/borrowed/evaluation.md) includes its
source overlay, tests, and run analysis. See [results](handoff/results.md) and
[procedures](handoff/procedures.md) for the Linux validation.

## Scope and dates

| Tier | Deliverable from the proposal |
|---|---|
| 75% | Copied `wait_recv`, correctness tests, eight active sockets, both request sizes, light-load CPU/p99 comparison |
| 100% | Full load/connection sweeps, wrapper comparison, reproducible figures and explanatory profiles |
| 125% | Read-only payload spans with explicit release, bounded outstanding data, memory and delayed-release evaluation |

Upcoming course dates from the local guidelines:

- **2026-11-24:** in-class work session; also the proposal's measurement-finish target.
- **2026-12-01 / 2026-12-03:** final presentation sessions; individual slot unconfirmed.
- **2026-12-08 / 2026-12-09:** required 20-minute final check-in, by sign-up.
- **2026-12-15:** roughly six-page workshop-style report (excluding references),
  code, and a script regenerating every report figure from raw data. The proposal
  also commits to submitting raw data.

The proposal's October milestones are historical targets, not evidence of
completed work. Replan from the current verified state; see
[open questions](handoff/open-questions.md).

## Sources and collaboration setup

The local proposal and guidelines are authoritative for the submitted plan and
course requirements. Preserve these originals unless explicitly asked to revise
them. Record agreed changes in the handoff notes. Source identities and hashes
are in [provenance](handoff/provenance.md).

This setup adapts ideas from the locally inspected
[lab template](https://github.com/yuyanchenglab/lab-claude-template): durable
handoffs, reproducible results, onboarding, and instructor updates. It uses one
shared project context, without the template's per-person duplication or project
locking. No template code or page styling was copied.

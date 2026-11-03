# Combining Wait and Receive in Junction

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

**2026-11-03: first native prototype implemented; Linux validation pending.**
The unchanged baseline is pinned at `306b7d1b428b884c5b5bfe0461459e0570800eea`
in `vendor/junction`; [junction.lock.json](junction.lock.json) records its inputs.
The copied-buffer prototype is in `worktrees/junction-wait-recv`, preserved as
[a reproducible patch](patches/junction/wait-recv-v1.patch). Ten shared-core tests
pass locally with sanitizers. The LibOS backend and real TCP tests have not been
compiled/run on Linux; no performance result exists. See
[prototype details](docs/wait-recv-v1.md) and [build status](docs/build.md).

CloudLab is the confirmed build and execution target. The proposal requests two
`c6525-25g` nodes, with `d6515` as a fallback; actual availability, access, and
reservations remain to be checked. This Mac is the editing/documentation host.

Start with [ONBOARD.md](ONBOARD.md) and [handoff/INDEX.md](handoff/INDEX.md).
Codex instructions live in [AGENTS.md](AGENTS.md).

## Repository map

| Path | Purpose |
|---|---|
| `Proposal/B7_Junction_Research_Proposal_new.pdf` | Original research proposal |
| `Proposal/B7_Junction_Research_Proposal_new.docx` | Editable proposal source |
| `CIS7000_project_guidelines.pdf` | Course requirements and project seeds |
| [AGENTS.md](AGENTS.md) | Persistent Codex guidance |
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
on local branch `wait-recv-v1` and are preserved in the artifact patch, with no
commit/push made. No Linux build or runtime test is verified yet; see
[procedures](handoff/procedures.md) for what has actually run.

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

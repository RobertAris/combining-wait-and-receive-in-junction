# Project guidance for Junction wait-and-receive

## Start and resume

- Read `README.md`, `handoff/INDEX.md`, `handoff/state.md`, and the concise
  `docs/project-brief.md`, then only task-relevant linked files. Read
  `ONBOARD.md` for first-time setup.
- Check `git status --short` before editing. Preserve unrelated changes and the
  original proposal/course documents, including untracked files.
- This is a CIS 7000 systems research project with instructor **Josh Fried**.
  CloudLab is the build/run target; the local Mac is for editing and analysis.
- Fixed source inputs are in `junction.lock.json`; current build/access status
  is in the handoff. Never invent commands, access, revisions, measurements, or
  milestone completion.

## Shared AI Lab workflow

Read `~/.local/share/ai-lab-kit/WORKFLOW.md` for shared coordination and compute
rules. Launch this project with `ailab start`; use `ailab models` for current
roles. Keep model/provider settings in the global AI Lab registry. Read the
project brief and memory files configured in `.ai-lab/project.json` for this
project's requirements, decisions, and state. This project's research and
CloudLab rules remain applicable. If the kit is absent on another machine, use
the portable guidance and handoff here and report that dependency.

## Work efficiently

- Make focused, reviewable changes within the requested task. Use a short plan
  for multi-step implementation/evaluation work; small edits need no ceremony.
- Read existing code and upstream conventions before adding interfaces. Match
  the language, formatting, build system, and logging already used there.
- Keep one shared handoff. Add nested guidance only when real code needs it.
  Project notes may be corrected as evidence changes; there is no PI lock.
- Native v1 lives in `worktrees/junction-wait-recv` on branch `wait-recv-v1`.
  Preserve `vendor/junction` as the unchanged baseline. Refresh the complete
  `patches/junction/wait-recv-v1.patch` and hash manifest after source changes,
  including new files, and verify reconstruction before ending implementation.
- The user's task authorizes routine local reads, edits, and relevant checks.
  Do not introduce per-file permission prompts or a parallel permission ledger.
  Codex's actual sandbox and session instructions govern access.
- Do not commit/push, publish/share, reserve CloudLab resources, or alter remote
  host configuration unless the user authorizes that action. Inspect privileged
  setup/test scripts and resource costs before running them. Existing action
  authorization carries forward; do not ask again for the same scope.
- Keep credentials and SSH private keys out of files and output. Use configured
  authentication; record only non-secret environment details needed to reproduce.

## Research and implementation contract

- Read `docs/experiment-plan.md` before changing the API, workload, or measurement
  method. Treat proposal behavior as intended until implementation is tested.
- Deliver the copied-buffer interface and an end-to-end experiment before the
  zero-copy stretch goal. Record substantive deviations and their reasons.
- Preserve single-reader/owning-thread close assumptions, bounded batches,
  nonblocking receive behavior, EOF/error handling, unread-data readiness,
  unregister-before-close, and the original timeout across stale readiness.
- Keep baseline, wrapper, and native variants matched. Do not change TCP,
  scheduling, sending, hardware, or workload treatment in only one variant.
- Use focused correctness tests for changed behavior and the applicable upstream
  checks once available. Never run a machine-altering test script blindly.
  Distinguish an unavailable check from a pass, and a development backend from a
  valid performance environment.

## Evidence and handoff

- Separate measured observations, interpretation, and hypotheses. Report failed
  runs, errors, timeouts, skipped checks, and uncertainty plainly.
- Every reported result must point to its raw data, producing command/script,
  exact code/submodule revisions (and dirty diff if applicable), configuration,
  environment, and repetitions/variation. Do not claim an improvement from one
  favorable run. Keep iokernel/network CPU accounting separate and explicit.
- Preserve raw data and original logs. Analysis and figure scripts must be
  rerunnable from those inputs without another CloudLab reservation.
- Use absolute dates (`YYYY-MM-DD`). Correct prior claims explicitly and retain
  superseded decisions/history with links to replacements.
- Before ending substantive work or a long session, update the relevant handoff
  files and their index: state/next action, decisions, procedures, gotchas,
  results, and unresolved questions. Keep entries short and link to evidence.
- For instructor updates, follow `updates/README.md`. Do not send or publish the
  page unless asked. Write for a systems instructor; explain what a result means
  and what decision is needed.
- End with what changed, validation performed, limitations, and the next concrete
  step. Full session workflow: `codex_workflow.md`.

<!-- ai-lab:project:start -->
AI Lab project memory:
- Read `.ai-lab/project.json`, `handoff/INDEX.md`, and `handoff/state.md` at task start; retrieve other handoff files only as relevant.
- Preserve existing project/lab governance and scientific constraints. Do not change dataset splits, evaluation methods, or experimental conclusions without an explicit task decision.
- Distinguish hypotheses from verified findings. Record seeds, configuration, code revision, and result paths for experiments.
- Workers return scoped task results and check evidence; the lead consolidates shared memory after acceptance. Keep current state concise and archive detail in task records.
- Project instructions take precedence over reusable AI Lab workflow defaults.
<!-- ai-lab:project:end -->

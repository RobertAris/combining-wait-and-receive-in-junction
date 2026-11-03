# Start here

## If you have five minutes

- **2026-11-03:** native prototype is written in `worktrees/junction-wait-recv`,
  preserved as `patches/junction/wait-recv-v1.patch`. Baseline `vendor/junction`
  stays unchanged at `306b7d1`. No Linux build/runtime result is verified yet.
- Ten shared-core tests pass locally with sanitizers; public ABI/generator and
  complete patch reconstruction checks pass. Twelve Junction TCP tests await
  Linux. [Prototype and validation limits](../docs/wait-recv-v1.md).
- The owner is allocating the first CloudLab node and will send its SSH command.
  Local macOS/arm64 remains the editing/inspection host.
- Next: inspect that node, build the pinned baseline, then compile and exercise
  the patched native path with the same environment. [Build procedure](../docs/build.md).
- For the meeting: [four prioritized design questions for Josh](../docs/josh-meeting-2026-11-03.md).
- The proposal's October targets have passed. Replan around the 75% outcome;
  measurements are targeted for **2026-11-24**, final artifacts **2026-12-15**.
- No CloudLab job, reservation, or remote process was started during setup.

## Pointers

| File | What it holds |
|---|---|
| [state.md](state.md) | Verified current state, active work, next action |
| [decisions.md](decisions.md) | Decisions, reasons, alternatives, changes to plan |
| [gotchas.md](gotchas.md) | Known pitfalls and operational caveats |
| [procedures.md](procedures.md) | Current commands, source map, verification status |
| [results.md](results.md) | Evidence-backed measurements and correction history |
| [open-questions.md](open-questions.md) | Unresolved choices and dependencies |
| [provenance.md](provenance.md) | Original documents, external sources, revision/data origins |
| [glossary.md](glossary.md) | Project terminology |
| [../docs/experiment-plan.md](../docs/experiment-plan.md) | Proposal semantics and evaluation contract |
| [../docs/build.md](../docs/build.md) | Fixed revision, build commands, current verification status |
| [../junction.lock.json](../junction.lock.json) | Source, direct dependency, and patch-set pins |
| [../docs/wait-recv-v1.md](../docs/wait-recv-v1.md) | Implemented prototype, API, and current limits |
| [../docs/josh-meeting-2026-11-03.md](../docs/josh-meeting-2026-11-03.md) | Questions and provisional recommendations for Josh |
| [../ONBOARD.md](../ONBOARD.md) | New chat/contributor and CloudLab setup |
| [../codex_workflow.md](../codex_workflow.md) | Session and reporting workflow |
| [../updates/README.md](../updates/README.md) | Instructor update workflow |
| [../updates/index.html](../updates/index.html) | Offline update page for Josh Fried |

`../AGENTS.md` contains persistent instructions; `../README.md` is the project
overview. Read only what the task needs beyond this index and current state.

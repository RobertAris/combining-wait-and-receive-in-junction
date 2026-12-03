# Project workflow

## A. Project setup and changes

Initial setup was performed on **2026-11-03** from the proposal, course guidelines,
and the local reference template. Keep `AGENTS.md` short and project-specific.
README/onboarding/handoff files remain editable as the project develops.
On **2026-11-09**, AI Lab was mapped to the same `handoff/` in
`.ai-lab/project.json`; its global workflow handles model roles and local compute
coordination. Use [ONBOARD.md](ONBOARD.md) for launch commands. This mapping does
not change Junction's scientific plan or CloudLab execution target.

When a project fact changes, verify its source, update its canonical note, and
fix the pointers affected by it. Do not duplicate full procedures or results in
multiple files. Leave unknown facts explicitly unconfirmed. New contributors
use the same project context; create separate worktrees for independent code
changes if useful, rather than duplicating the documentation per person.

## B. Begin or resume work

1. Read `README.md`, `docs/project-brief.md`, `handoff/INDEX.md`, and
   `handoff/state.md`.
2. Check the working tree and any unfinished process/resource recorded there.
3. Follow the pointers relevant to the requested task. Establish an observable
   outcome and the smallest useful correctness/measurement check.
4. Proceed with authorized local work. Ask only for missing facts or a material
   decision that cannot be resolved from the repository. Continue independent
   work while waiting when possible.

## C. Maintain the handoff

Do this at the end of substantive work, before a long chat ends, and whenever a
hard-won discovery would save repeating work.

| What changed | Where it belongs |
|---|---|
| Current state, running work, immediate next action | `handoff/state.md`; refresh the brief index summary |
| Decision, reason, alternative, or deviation from proposal | `handoff/decisions.md` |
| Symptom, cause, workaround/fix | `handoff/gotchas.md` |
| Verified command, environment, inputs/outputs | `handoff/procedures.md` |
| Measured result or correction | `handoff/results.md`, linked to raw evidence |
| Unresolved question or dependency | `handoff/open-questions.md`, with owner/date |
| Source/data/revision/environment origin | `handoff/provenance.md` |
| Stable project terminology | `handoff/glossary.md` |

Use absolute dates. Retain superseded decisions and identify the replacement.
For a result correction, add an explicit correction linked to the original
entry; do not silently rewrite the research history. Keep the index concise.

## D. Prepare an update for Josh Fried

Follow [updates/README.md](updates/README.md). Refresh the current section of
[the HTML page](updates/index.html), preserving older updates as dated collapsed
sections. Use verified result links and clearly label absent data.

Include: main finding/change, decisions needed, status, method, results with
variation, and ordered next steps. Open the page locally and check its links,
figures, narrow layout, and print view. Preparing a page does not authorize
emailing, uploading, or publishing it.

## E. Preserve the final artifact

The deliverable must regenerate all report figures from retained raw data on a
machine without a new benchmark run. Record code/submodule revisions,
configuration, analysis dependencies, commands, and a data inventory/checksums.
Back up raw evidence and code before releasing CloudLab nodes. Document an
honest negative result as carefully as an improvement.

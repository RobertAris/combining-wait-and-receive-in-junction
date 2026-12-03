# Sources and provenance

Last reviewed: 2026-11-03. This records what was inspected during repository setup;
it does not establish that a Junction build or experiment has run.

## Local project sources

| Source | Role | Status at initial inspection |
|---|---|---|
| [Research proposal PDF](../Proposal/B7_Junction_Research_Proposal_new.pdf) | Proposed question, interface scope, comparisons, resources, milestones | Existing, untracked |
| [Research proposal DOCX](../Proposal/B7_Junction_Research_Proposal_new.docx) | Editable proposal source | Existing, untracked |
| [CIS7000 guidelines](../CIS7000_project_guidelines.pdf) | Course requirements and deliverables | Existing, untracked |

These originals were inspected on 2026-11-03 and left unchanged. Historical
milestones in the proposal are plans, not completed-work evidence. Current progress
belongs in [state.md](state.md); verified findings belong in [results.md](results.md).

SHA-256 at inspection:

```text
3e0ea3fa240e5c9ebffcb8ce5d67b8135aebdbd50eaa518b7c702d44cbbc9844  CIS7000_project_guidelines.pdf
d2e6e7aeef54eb767b03a4a2a8e9c4f29345b755a6170c919ff2676eb802845d  Proposal/B7_Junction_Research_Proposal_new.pdf
f2aaca17fff79bd60f687d34d753893e575958bf67020d0e0975a3280ee41ea7  Proposal/B7_Junction_Research_Proposal_new.docx
```

## Upstream documentation

The [Junction repository and README](https://github.com/JunctionOS/junction) and
selected files on its `main` branch were initially read on 2026-11-03 for onboarding
and source navigation. Branch URLs can change. Later on 2026-11-03, the owner
authorized beginning the build: `git ls-remote` resolved `main` to
`306b7d1b428b884c5b5bfe0461459e0570800eea`, which was fetched and checked out
unchanged in `vendor/junction`. Its tree is
`bd55681f525ef6a4aa0b83c0f061d6f31978c1ff`; all six direct submodules remain
uninitialized locally. [junction.lock.json](../junction.lock.json) records their
gitlink commits and upstream patch-set checksums. No Linux build or runtime test
is confirmed yet. Use [procedures.md](procedures.md) for the current setup record.

The inspected [submodule declarations](https://github.com/JunctionOS/junction/blob/main/.gitmodules)
point `lib/caladan` at `shenango/caladan`; Junction also supplies
[Caladan patches](https://github.com/JunctionOS/junction/tree/main/lib/patches/caladan).
Future implementation claims must name the actual Junction commit, submodule commits,
applied patches, and local changes, rather than assuming today's upstream branches.

Pinned installers and CI were then inspected from the actual checkout. CI names
Rust 1.82; the CMake installer names 3.31.5 and its expected executable checksum.
The externally fetched Corrosion tag `v0.5.1` resolved through `git ls-remote` to
`b1fab721655c5c4b1b08a083d3cd29f163af75d0`. These intended inputs are in the lock;
actual packages, recursive submodules, patched trees, Rust crates, and binaries
must still be captured from the Linux build. Official `git am` patch application
can produce different commit IDs with identical source trees; retain both.

## Native prototype source

Later on 2026-11-03 the owner explicitly requested immediate implementation.
Branch/worktree `wait-recv-v1` starts from the fixed base above, separately from
the unchanged vendor checkout. All nine native source/build-file changes are
preserved in [the patch](../patches/junction/wait-recv-v1.patch) with
[base, patch, and file hashes](../patches/junction/wait-recv-v1.json). A fresh
temporary checkout reproduced those hashes. No implementation commit/push exists.
Local validation evidence is [here](../artifacts/wait-recv-v1/local-validation.json);
the native Linux build/runtime remains unverified.

The proposal cites [Demikernel, SOSP 2021](https://irenezhang.net/papers/demikernel-sosp21.pdf)
and [Junction, NSDI 2024](https://www.usenix.org/system/files/nsdi24-fried.pdf).
These papers were identified from the proposal and were **not read during setup**.
Its [CloudLab hardware reference](https://docs.cloudlab.us/hardware.html) is a lead;
node allocation and actual machine/NIC configuration remain unverified.

## Setup inspiration

The template at `/Users/robertjahnke/lab-claude-template`, commit
`72422b1851f2d692f1d54171720fa47539733054`, was read without modification.
Its durable handoffs, evidence tracking, onboarding, and update structure informed
this setup. Project guidance was written for Junction and Codex rather than copied.

## Shared AI Lab onboarding (2026-11-09)

The local kit at `~/.local/share/ai-lab-kit` was inspected at Git revision
`26f6208fe2ac8c4ceffea509e6ce66c7c3e3e55e`. Its `onboard.md` and
`WORKFLOW.md` supplied the coordination/memory workflow; `ailab models` was
queried for current roles rather than copying a model table into this project.
The kit version recorded in [project.json](../.ai-lab/project.json) is scaffold
version `2.0`, not a runtime pin. The original proposal remains the scientific
basis; the [project brief](../docs/project-brief.md) cites its sections and
reconciles D5-D6 with the 2026-11-03 prototype record. The editable DOCX text
was reread for this migration; no source artifact was changed.

## Future experiment records

For each input, workload, run, or derived figure, record its origin/version, code
revision, command/configuration, machine setup, raw output/log paths, and processing
script. Keep raw measurements intact and document exclusions. Follow the
[experiment plan](../docs/experiment-plan.md); record protocol changes in
[decisions.md](decisions.md) and unresolved provenance in [open-questions.md](open-questions.md).

## 2026-12-01 source and evidence

The primary build used fixed Junction revision
`306b7d1b428b884c5b5bfe0461459e0570800eea` and the separately preserved
native patch `b36e10790b635874dde26dd86257b72427fb02f08ae3683492ccc82f259cb6d3`.
The Linux records bind the tested Cargo.lock, compiler, fetched revisions,
recursive dependencies and installed loaders to the archived trees.
[Matched build inputs](../artifacts/cloudlab-2026-12-01/morning/matched-builds.json)
and [three full archive checks](../artifacts/cloudlab-2026-12-01/morning/verification/full-archive-check.txt).

The alternative compatibility probe used authenticated Ubuntu Jammy packages,
an unmodified trace translation unit from the pinned checkout and a text
response file whose values were obtained from the reference Noble
preprocessor. The probe ran on the existing Noble kernel.
[Commands, package versions and source hashes](../artifacts/cloudlab-2026-12-01/morning/compat-jammy/).

Both December userspace builds use the same Junction revision, exact native patch, Cargo.lock, dependency trees and fetched revisions. Jammy's narrow tracing compiler input has its own data and source hashes. Distinct host ELF requirements, kernel compile-only observations, userspace guest tests and archive digests are [recorded with the build](../artifacts/cloudlab-2026-12-01/morning/compat-jammy/compatibility.json) and [five complete archived trees](../artifacts/cloudlab-2026-12-01/morning/verification/five-full-build-archives.json).

## Scheduled-poll client used on the physical pair, 2026-12-02

The compiled-client trials identify the selected installed ELF by SHA-256 `9a8e609313ecf2ec04c1f6d8e844c23ecf8231f8ba82384699c44dbd4bc05ac3`. Its compiler input `phase_engine.c` has SHA-256 `4b20db13093e64f86ae80f8b4cd42f892a42ce336d1836173df9b4be5c2be518`. Both original files are in the client role mirror. The commit-independent project source snapshot taken for the grid also contains the later optional sparse-client implementation. Use the [mirrored producer files](../artifacts/cloudlab-2026-12-01/pair-329924/mirrors/client/evidence/client-poll.UrQ5wFw6/) and [full GCC command, flags and build hashes](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-grid/client-library.json) to reconstruct the executed client.

## Implementation and review records

As of the 2026-12-02 travel checkpoint, AI Lab had accepted 25 bounded implementation tasks in isolated worktrees. All 25 ran on cloud executors. Thirteen qualified for automatic local execution and routed to cloud when the local inference endpoint refused the connection. Ten tasks were scoped for cloud execution by the lead and two used cloud routing for process or signal supervision. The receipts record 22 independent reviews and three completion reviews. Each accepted worktree has its own check results. The lead's integration records identify the files and checks used in the combined project. [Managed task receipts](../.ai-lab/completions/), [physical integration and checks](../artifacts/cloudlab-2026-12-01/pair-329924/) and [41-command Mac release check](../artifacts/cloudlab-2026-12-01/pair-329924/release-checks-20261202T143839297597Z/checks.json).

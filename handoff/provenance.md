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

## Future experiment records

For each input, workload, run, or derived figure, record its origin/version, code
revision, command/configuration, machine setup, raw output/log paths, and processing
script. Keep raw measurements intact and document exclusions. Follow the
[experiment plan](../docs/experiment-plan.md); record protocol changes in
[decisions.md](decisions.md) and unresolved provenance in [open-questions.md](open-questions.md).

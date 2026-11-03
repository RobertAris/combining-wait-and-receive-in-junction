# Current state

Last updated: **2026-11-03**. Scope: this repository and the setup work recorded here.

## Verified

- The initial tracked repository contained only a one-line README. The proposal
  PDF/DOCX and course-guidelines PDF were present but untracked. They were read
  and preserved; see [provenance](provenance.md).
- The submitted plan is a copied-buffer native `wait_recv` interface in Junction,
  compared against tuned epoll/recv and an equivalent application wrapper.
- Root Codex guidance, onboarding, shared handoff notes, an experiment plan, and
  an offline instructor update page have been prepared.
- Owner confirmed CloudLab execution and HTML updates for Josh Fried on
  **2026-11-03**.
- The owner then authorized beginning the fixed-revision build. Upstream `main`
  resolved to `306b7d1b428b884c5b5bfe0461459e0570800eea`; the unchanged detached
  checkout is at `vendor/junction`. `junction.lock.json` captures its source tree,
  six direct submodule commits, and the Caladan/glibc patch-set hashes.
- The pinned source's installers/CI were inspected. Logged checkout/build/source
  verification/evidence scripts are prepared. CloudLab installation and
  compilation have not run yet.
- The owner subsequently requested immediate prototype implementation and
  meeting questions for Josh. Branch/worktree `wait-recv-v1` now contains the
  native copied-buffer API/backend, shared queue/deadline core, and twelve
  Junction TCP tests. Baseline `vendor/junction` remains unchanged.
- All nine source/build changes are preserved in
  `patches/junction/wait-recv-v1.patch` plus a hash manifest. Local core/ABI/
  generator/reconstruction checks pass; concrete LibOS Linux validation is
  still pending. [Prototype details](../docs/wait-recv-v1.md).
- [Four prioritized questions](../docs/josh-meeting-2026-11-03.md) cover the native
  integration boundary, ownership/lifetime scope, batch/terminal semantics,
  and fair attribution of CPU savings.

## Setup validation

- Checked 77 local Markdown/HTML links, Markdown heading targets, HTML ID
  uniqueness/accessibility references, and absence of external page assets.
- All three original-document SHA-256 values still match their inspection hashes.
- `git diff --check` passed; documentation received an independent content review.
- The report rendered in Safari and its visible layout was inspected. Narrow
  layouts, dark mode, print preview, and future archived-entry behavior have not
  been exercised; the reporting guide includes those checks before a meeting.
- These checks validate the collaboration artifacts, not Junction correctness
  or performance. No Junction build/test was available to run.

## Fixed-source preparation checks

- Repeated pinned checkout and source-manifest verification passed locally;
  the vendor source remains unchanged. Direct submodules are uninitialized.
- Shell syntax checks passed. The build wrapper rejects Darwin/arm64 before
  installation/output creation; checkout rejects a wrong origin and local work.
- Evidence collection was exercised on the source checkout and a temporary
  fixture for tracked diffs, lock/config copies, compiler selection, fetched
  dependency state, binary hashing, and overwrite refusal.
- The installed-source guard correctly rejects missing submodules. Successful
  compilation and Linux phase execution remain unverified until a node is ready.
- A temporary submodule fixture confirmed that official patched trees pass even
  with new `git am` commit IDs, tracked tampering fails, and real indexes/HEADs/
  source files remain unchanged by validation.

## Prototype validation

- Ten shared production queue/deadline tests pass under Clang 21, C++20, ASan,
  and UBSan on this Darwin/arm64 host.
- Public native C11/C++20 ABI syntax checks targeting Linux x86_64 pass. A
  generator fixture confirms private slot 511 in both dispatch tables without
  consuming Linux slot 456. Source review checked entry context and lock order.
- A fresh temporary source checkout recreated the complete patch: all nine
  file hashes and the full diff hash match. Evidence is indexed as R001 in
  [results](results.md).
- Native backend compilation, twelve real TCP tests, runtime signal/stack
  switching behavior, and performance remain unverified. SO_LINGER reset
  injection can skip and will need an external Linux peer if unsupported.

## Not yet verified

- CloudLab membership, SSH access, hardware availability, node image, reservation,
  storage, and actual resource consumption.
- A Junction build, upstream/native TCP tests, running echo baseline, or native
  API runtime correctness. Native source now exists; it is not Linux-validated.
- Any experiment result or completion of the proposal's October milestones.
- Work or files on other machines/checkouts.

## Running work / resources

No project benchmark, CloudLab reservation, remote installer/job, or `iokerneld`
was started by Codex. The owner is allocating the first node and will send its
SSH command. No parent-repository commit or push was made. Original source
documents remain unchanged.

Owner reports the experiment is scheduled for **2026-11-03 at 15:00 Eastern**.
The node is not yet confirmed Ready and no SSH target is available. Next required
input: full CloudLab node SSH command when ready; expiration time is helpful.

## Next, in order

1. Receive the new CloudLab SSH target from the owner. Inspect node/image,
   storage, sudo, and matching kernel headers; no credentials in the notes.
2. Stage the project lock/scripts, recreate the exact source, and run the logged
   install/build phases in [docs/build.md](../docs/build.md). Preserve failures
   and resolve any host/dependency compatibility issues with evidence.
3. Apply the preserved native patch to a separate source checkout, compile with
   the same environment, and run its Junction-only correctness tests. Preserve
   logs/diffs and distinguish compile success from actual runtime success.
4. Discuss the meeting questions, establish the epoll echo baseline/wrapper,
   and collect end-to-end CPU/latency evidence before extending into zero-copy.

Success for that first implementation session: a reproducible upstream revision
and environment, one working baseline run, saved logs/configuration, and exact
source locations for the proposed change. This is the next task, not a claim
that source setup has already happened.

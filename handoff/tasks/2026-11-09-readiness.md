# Build-readiness coordination — 2026-11-09

Scope: resume the recorded baseline/native Linux validation task. CloudLab
SSH target and expiration were initially unavailable, then supplied by the owner;
execution continued in the [CloudLab session](2026-11-09-cloudlab-build.md). The lead owned
integration and scientific choices. No workload, API behavior, native source,
source lock, reservation, remote host, commit, or push changed.

## Inputs and worker records

- Artifact HEAD: `b7ab766d707d41efb95bbb064ff7587874485692`, with pre-existing
  uncommitted AI Lab onboarding work preserved. This task's recorder edit is
  uncommitted; its exact diff and before/after hashes are retained below.
- Baseline/native HEAD: `306b7d1b428b884c5b5bfe0461459e0570800eea`. The baseline
  pre-install verifier passed. All nine native files and the complete worktree
  diff match [the manifest](../../patches/junction/wait-recv-v1.json), patch hash
  `3b3c675b1d1689d4b4a67125aaa9af0ae04c483df71fb5a2947f8189fb49f8c8`.
- Configured research agent (Astra Max): read-only build/install/evidence review.
  Identified the post-install patch-helper ordering trap and two recorder gaps.
  No demonstrated Linux build failure; fetched Caladan internals remain to be
  inspected after dependency initialization.
- Configured reviewer (Astra High): reviewed the nine native changes and upstream
  interfaces. No confirmed compile blocker. Found pending-connect admission
  below; later accepted the recorder diff without additional findings.
- Configured implementer (Sol 6.1 Extra High): sole editing worker, owned only
  `scripts/record-build.py`; lead remained read-only until ownership returned.
  No concurrent editing workers or project Git mutations. Completed task record:
  [raw worker record](../../scratch/readiness-2026-11-09/recorder-validation/task-record.md).

## Accepted changes and dispositions

1. Pinned `vendor/junction/junction/CMakeLists.txt:4-12` fetches GoogleTest, but
   the recorder captured only Corrosion. The recorder now retains GoogleTest
   HEAD/tree/status/tracked diff and explicitly marks a missing checkout.
2. That CMake file's lines 142-154 use `install/bin/ld.so` to select the custom
   interpreter. The recorder now hashes that path, retaining existing fields
   and missing/error behavior. Its presence and individual probe results still
   need inspection; metadata collection is not a successful-build assertion.
3. `apply-wait-recv.sh:25` calls a clean-checkout guard that rejects officially
   patched submodules. Adopt the [separate native sequence](../../docs/build.md#separate-native-build-sequence-reviewed-2026-11-09-not-executed):
   guarded installation first, direct checksum-verified patch application next.
   Reuse baseline Cargo.lock and compare actual compilers and dependency trees.
   No baseline guard was weakened. GoogleTest's resolved revision is not yet
   locked; first build must capture it and keep both variants matched.
4. Native `tcp_socket.h:30-32` tests `kSockConnected`; upstream `Connect` assigns
   that state before `GetStatus` confirms a nonblocking dial. `wait_recv.cc:50`
   therefore admits a pending connection. Corrected the documentation's earlier
   unconditional enforcement claim. The connected-socket requirement remains;
   callers must complete setup. Accepted server sockets are suitable for the
   first validation. A controlled Linux rejection/completion regression and
   enforcement fix remain open, preserving EOF/reset behavior on established
   sockets. Runtime consequences are unverified; this is not a measured failure.

## Validation and evidence

The lead inspected the fixture driver, summary, recorded outputs/exit codes and
source identity. **26 assertions passed** for initialized/missing GoogleTest,
dirty dependency diffs, Corrosion compatibility, direct/symlinked loader hashes,
source/Git preservation, and evidence overwrite refusal (expected exit 2).
Python syntax and whitespace checks passed. The fixture stubs system/compiler/
Rust probes and runs local Git repositories only; it performs no upstream build.

- [Assertion summary](../../scratch/readiness-2026-11-09/recorder-validation/validation-summary.json)
- [Exact invocation](../../scratch/readiness-2026-11-09/recorder-validation/validation-execution.json)
  and [raw command log](../../scratch/readiness-2026-11-09/recorder-validation/commands.jsonl)
- [Fixture driver](../../scratch/readiness-2026-11-09/recorder-validation/validate_record_build.py),
  [stdout](../../scratch/readiness-2026-11-09/recorder-validation/validation.stdout.txt),
  [static checks](../../scratch/readiness-2026-11-09/recorder-validation/static-checks.json)
- [Exact script diff](../../scratch/readiness-2026-11-09/recorder-validation/record-build.diff)
  and [after identity](../../scratch/readiness-2026-11-09/recorder-validation/source-after.json).
  Script SHA-256 changed from
  `667d18412713e0b7d6b3adecb37dae9b9a54c16fb23f08cdd2745355e282e2bf` to
  `f92ed8719dedac59d53aed170e97b8231f0088065375500aca52cf930d4aaa2b`.

The complete original fixture is preserved at
`/tmp/record-build-provenance-20261109-n03rwm8y/` and copied without changing logs
to `scratch/readiness-2026-11-09/recorder-validation/`. The latter is ignored local
runtime storage, not a portable Git artifact; copy it separately when migrating.
Logs retain their actual original paths. To repeat, copy the fixture driver into
a new empty directory and run it with Python 3; its `PROJECT` path must identify
this checkout. Do not rerun in the retained evidence directory.

No R002 research result is created: these are source/provenance checks. Existing
R001 core tests were not repeated against unchanged native source. Linux backend
compilation, twelve TCP tests, signal/stack switching, reset injection, and
performance remain unverified. The next action is current-node inventory, then
the guarded baseline install/build and separate native validation.

# Results and evidence

**2026-11-03: no Junction runtime or performance experiment has run.** The
proposal is a hypothesis/plan, not evidence of a speedup. The first portable
correctness validation is recorded below; it does not prove LibOS integration.

## R001 - Portable prototype validation (2026-11-03)

- Question: does the shared ready-queue/deadline policy satisfy the initial
  batching, stale-event, terminal, and timeout invariants?
- Observation: **10 deterministic tests passed** with Apple Clang 21, C++20,
  strict warnings, AddressSanitizer, and UndefinedBehaviorSanitizer on
  Darwin/arm64. The source exercised is the same core included by the native
  backend, not a second epoll/recv implementation.
- C11/C++20 Linux x86_64 public-header syntax and a dispatch generator fixture
  also passed. Patch reconstruction verified all nine source/build file hashes
  and the complete diff hash in a fresh temporary worktree.
- Base: `306b7d1b428b884c5b5bfe0461459e0570800eea`; exact native patch/file hashes:
  [manifest](../patches/junction/wait-recv-v1.json). Commands, compiler, host,
  output, and exit statuses: [evidence](../artifacts/wait-recv-v1/local-validation.json).
- Limits: concrete LibOS backend and twelve real TCP tests are uncompiled/unrun
  on Linux. Reset injection may skip without SO_LINGER support. No latency,
  throughput, CPU savings, or run-to-run performance variation was measured.

Setup/documentation checks stay in session state and are not research results.

## Add an entry when a real result exists

Assign a stable ID (`R001`, then `R002`, ...). Include:

- Date and question; observed outcome, including negative/failed results.
- Exact project/Junction/submodule revision and any uncommitted patch snapshot.
- Variant, configuration, hardware/OS/backend, and producing command/script.
- Raw output, logs, manifest, and analysis/figure paths or durable artifact URL.
- Request/load/connection parameters, warm-up, duration, completed request count,
  errors/timeouts, repetitions, and variation.
- CPU accounting boundaries and latency timing definition.
- Interpretation and limitations separately from the measured numbers.

Use [the experiment plan](../docs/experiment-plan.md#evidence-for-every-run) for
the run-level record. Re-read the source output before reusing a number in a
report or update. A correction gets a new dated entry linked to the old ID;
preserve the original claim and explain why it changed.

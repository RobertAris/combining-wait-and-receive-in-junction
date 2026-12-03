# Procedures and source leads

The [2026-12-01 morning checkpoint](tasks/2026-12-01-morning.md) links the
actual Ubuntu 24.04 build, TAP runtime and restore commands. The
[two-node procedure](../docs/two-node-run.md) covers the physical link and
host-specific checks for the next allocation.

## Build-readiness checks (2026-11-09)

`python3 scripts/verify-junction.py vendor/junction junction.lock.json` passed.
All nine native files and `git diff --binary HEAD` matched the existing patch
manifest; no native source changed or portable core test was repeated.

`scripts/record-build.py` now records GoogleTest's fetched Git state and the
`install/bin/ld.so` binary. A disposable local Git fixture passed 26 assertions,
including missing inputs, dirty dependency diffs, loader/symlink hashes,
unchanged source/index state, and overwrite refusal. Python syntax and
`git diff --check` passed; an independent reviewer accepted the source change.
Tool probes were stubbed: this validates recording behavior, not a real toolchain.

Exact invocation, fixture driver, logs, script hashes and rerun instructions are
linked from the [task record](tasks/2026-11-09-readiness.md). Raw evidence remains
local under `scratch/readiness-2026-11-09/recorder-validation/` (ignored runtime
storage); preserve that directory separately when moving machines.

Use the [separate native build sequence](../docs/build.md#separate-native-build-sequence-reviewed-2026-11-09-not-executed)
on Linux. It avoids rerunning the clean-checkout helper after official submodule
patching and requires comparing actual compiler/dependency inputs. No remote
step or native TCP test has been executed.

## AI Lab onboarding checks (2026-11-09)

From this repository's Git root on the local Mac, the following commands exited
zero after configuring `.ai-lab/project.json` and running `project-init`:

```sh
ailab models
ailab project-init --repo "$PWD"
ailab context --repo "$PWD"
ailab start --repo "$PWD" --intelligence high --dry-run
ailab start --repo "$PWD" --intelligence max --dry-run
ailab day build --repo "$PWD" --dry-run
git diff --check
```

`ailab context` included root instructions, `handoff/INDEX.md`,
`handoff/state.md`, and `docs/project-brief.md` with no abbreviated-context
marker. High/Max selected the cloud lead (`gpt-6-astra`, high/max); build selected
the cloud implementer (`gpt-6.1-sol`, xhigh). These are the roles reported by
`ailab models` on this date, not a project-pinned role table. The dry-runs only
constructed commands; they did not start a model, test a provider, or run
Junction. In this restricted Codex session the dry-runs first failed because
the kit could not create its external configuration lock; they passed when that
specific filesystem access was allowed. Targeted local Markdown links had no
missing targets, and all three original document hashes still match
[provenance](provenance.md).

## Fixed source preparation (verified 2026-11-03)

Upstream `main` was resolved, fetched, and detached at
`306b7d1b428b884c5b5bfe0461459e0570800eea`. `vendor/junction` is clean and ignored
by this artifact repository. The source pins and patch-set hashes are in
`junction.lock.json`. Repeating the local checkout command succeeded without
fetching or changing the source:

```sh
bash scripts/checkout-junction.sh
```

The logged build wrapper rejects this Darwin/arm64 host before installation or
output creation. Linux installation/build has not run. Owner will supply the
SSH command after allocating the first node. The prepared remote sequence,
initial image/toolchain choices, and evidence requirements are in
[docs/build.md](../docs/build.md); those remote commands remain unverified.

## Local project checks (performed during setup)

The native v1 source/reconstruction/local test commands and current validation
limits are in [docs/wait-recv-v1.md](../docs/wait-recv-v1.md). The unchanged-source
build wrapper below remains baseline-only. Build the preserved native variant
explicitly with the same toolchain and log it as a separate experiment input.

From this repository root:

```sh
git status --short
git ls-files
git remote -v
uname -srm
```

Initial tracked content: README only. Local host: Darwin/arm64. Origin is
`https://github.com/RobertAris/combining-wait-and-receive-in-junction`.
No commit/push was performed. Original document hashes are in
[provenance](provenance.md).

## CloudLab setup sequence (not yet executed)

1. Verify project access, node pair/image, SSH, and persistent storage; inspect
   the chosen network interfaces before touching them.
2. Recreate the fixed checkout from `junction.lock.json`. Record recursive
   submodule commits and applied Junction patch trees after installation.
3. Inspect the pinned scripts and their machine effects before dependency setup.
4. Install/build only on the intended Linux host, capturing logs and failures.
5. Validate networking/core scheduler and an unmodified echo service before
   implementing the new operation. Save all runtime configuration.
6. Replace the reference commands below with verified commands, working directory,
   inputs/outputs, duration, and evidence links as they succeed.

### Upstream reference commands, not a ready-to-run recipe

The [upstream README](https://github.com/JunctionOS/junction#readme), inspected
on 2026-11-03 on unpinned `main`, names:

| Command/path relative to Junction | Role and caution |
|---|---|
| `scripts/install.sh` | Ubuntu package/dependency installation; privileged changes |
| `scripts/build.sh` | Compile Junction; inspect flags at chosen revision |
| `scripts/build.sh -d` | Documented debug build |
| `lib/caladan/scripts/setup_machine.sh` | Machine/core/network setup; privileged |
| `lib/caladan/iokerneld` | Scheduler/network process; backend arguments matter |
| `build/junction/junction_run` | Container runner; needs actual runtime config |
| `scripts/test.sh` | Unit/end-to-end runner; machine changes and scheduler termination |

README also documents a Rust toolchain installation. Check the pinned revision's
requirements before installing toolchains. Do not run installers on this Mac.
See [gotchas](gotchas.md) for submodule resets and test-runner process termination.
The commands above are not evidence that a toolchain, scheduler, or backend works.

## Source map to recheck at the pinned revision

These paths/symbols were inspected on unpinned upstream `main`; they are leads,
not a completed architecture trace or promised extension points.

| Path | Observed role |
|---|---|
| [junction/fs/poll.cc](https://github.com/JunctionOS/junction/blob/main/junction/fs/poll.cc) | `EPollFile::Wait`, event delivery, epoll interfaces |
| [junction/net/net.cc](https://github.com/JunctionOS/junction/blob/main/junction/net/net.cc) | Receive entry points and nonblocking receive flag handling |
| [junction/net/tcp_socket.h](https://github.com/JunctionOS/junction/blob/main/junction/net/tcp_socket.h) | TCP read delegation and poll-source connection |
| [junction/net/caladan_poll.cc](https://github.com/JunctionOS/junction/blob/main/junction/net/caladan_poll.cc) | Runtime readiness set/clear bridge |
| [lib/patches/caladan](https://github.com/JunctionOS/junction/tree/main/lib/patches/caladan) | Junction patches to the runtime; include in buffer-lifetime tracing |

Upstream `junction/net/` also lists test files such as `tcp_bench_test.cc` and
`udp_socket_test.cc`; their contents were not reviewed. Inspect the actual test
conventions before adding correctness cases. Find the pinned patched Caladan
TCP receive/buffer code rather than assuming pristine Caladan behavior.

## Add a verified procedure

Record date, environment/revision, working directory, exact command/configuration,
inputs, outputs/log paths, expected vs observed behavior, exit status, approximate
runtime/resources, and any cleanup. Keep secrets out. Mark failed attempts as
failed; preserve useful diagnostics. A tool-discovery or dry-run command can
still have side effects, so inspect it first.

## Offline study and profiling replay, 2026-12-01

Use Python 3 with Matplotlib and a fresh output directory. The source reader
validates the executed commands, controller hashes, guest/host observations and
per-request rows before producing its three figures, run ledger, summaries and
paired differences.

```sh
M=artifacts/cloudlab-2026-12-01/morning
python3 benchmark/analyze.py "$M/studies/matrix-tap" --output /tmp/junction-matrix-replay
python3 benchmark/check_generator_analysis.py "$M/studies/fresh-restore-tap" "$M/studies/compiled-fixture-tap"
CASE=b1-r64-a8-s4096-q10000-native
python3 benchmark/summarize_profile.py --case "$M/studies/profile-cut-verified/runs/$CASE" \
  --profile "$M/studies/profile-cut-verified/profiles/$CASE" --output /tmp/junction-native-profile.json
```

The profile reader consumes raw perf dumps and decoded samples, kernel and
process identity receipts, 100-Hz Linux ticks, and the causal clock window.
Use [the physical run procedure](../docs/two-node-run.md) for independent
Linux controls, live workloads and separated profile collection.

## Move the validated builds to another allocation

Use the [two-node runbook](../docs/two-node-run.md) and [matching kits](../artifacts/cloudlab-2026-12-01/morning/evening/README.md). Verify each outer archive after transfer and the tools' 53-member internal manifest after extraction. Use actual NIC, CPU, host glibc and running-kernel module evidence to select and validate the server runtime. Repeat the link qualification and a bounded two-size smoke before freezing the five-block physical pilot. The balanced planner was independently checked on a dry-run physical schedule. [Planner review](../artifacts/cloudlab-2026-12-01/morning/ordering-review/).

### Final local regression checks, 2026-12-02

The complete Mac check run covered source reconstruction and sanitizers, both generators and their negative cases, host/clock and packet accounting, the independent role mirror, control qualification, exact 5/6-permutation scheduling, all analysis and figure readers, the two-process CPU and paired precision figure, and cancellation of the supervised D32 transport. All 40 commands exited zero. Run `python3 artifacts/cloudlab-2026-12-01/pair-329924/check-local-release.py` from the project root for a fresh output directory. The Linux epoll server and Junction suites have separate physical execution records. [Commands, source hashes and logs](../artifacts/cloudlab-2026-12-01/pair-329924/release-checks-20261202T135348114455Z/checks.json).

## Restore the final project (2026-12-02)

Start with the [three-part archive guide](../artifacts/release-2026-12-02/README.md) to validate compressed digests and all relative-path members. Use the [report reproduction commands](../report/README.md) in the extracted root to regenerate seven studies, the figures, paper and slides. The separate raw repeat auditor also checks all three latency origins, both role copies and the frozen order.

The [final publication replay](../artifacts/cloudlab-2026-12-01/pair-329924/publication-replays/20261202T222023040594Z/verified.json) recovered 21 byte-identical tables. The [publication check](../artifacts/cloudlab-2026-12-01/pair-329924/publication-reviews/20261202-final/distribution.json) compares the distributed paper, presentation and figures with the independently reviewed copies and verifies 40 local PDF annotations.

Restore the three base archives and the final Junction supplement into one root. Run the standalone reproduction command on that root and the offline eight-worker verifier to rebuild and check the results. [Final restore guide](../artifacts/release-junction-final-2026-12-02/README.md).

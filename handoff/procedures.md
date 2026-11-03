# Procedures and source leads

Last reviewed **2026-11-03**. No Junction build/run/test command has been verified
on this project yet. Keep verified commands separate from upstream instructions.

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

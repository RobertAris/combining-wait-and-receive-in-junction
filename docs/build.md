# Fixed-revision build

## Verified on Ubuntu 24.04.5 (2026-12-01)

The pristine baseline and copied-buffer variant built on `amd124` with GCC
13, Rust 1.99.1 and the retained Cargo.lock. The operating system's own libc
and Linux UAPI headers passed the complete `strace_maps.cc` syntax probe.
Both checkouts matched all 22 recursive dependency trees and both fetched
source revisions. The later registration revision also built on the same
native checkout. [Actual build commands, inputs, binaries and tests](../handoff/tasks/2026-12-01-morning.md).

## Verified in Ubuntu 22.04.5 userspace (2026-12-01)

On the same pinned upstream and native patch, the Ubuntu 22.04 headers reproduced the eleven missing tracing constants from November. A GCC C++ launcher supplies the recorded response file only when compiling `junction/syscall/strace_maps.cc`; both full variants built against GCC 12.3 and glibc 2.35. Each variant ran its TCP suite in both entry modes on the morning 6.8 kernel. A separate source build against 5.15.0-198 headers verified both module compatibility strings. Runtime validation on a 5.15 kernel remains open. The compact kit, complete trees, exact package lists and first bootstrap failure are retained. [Compiler launcher](../artifacts/cloudlab-2026-12-01/morning/compat-jammy/cxx-launcher.sh), [build and test record](../handoff/results.md#r009---ubuntu-2204-compatibility-and-upstream-network-regression-2026-12-01) and [restart instructions](../artifacts/cloudlab-2026-12-01/morning/evening/README.md).

## Earlier execution status (2026-11-09)

The first session used supplied Ubuntu 22.04 nodes. Dependencies installed, but
both whole builds failed: first Cargo 1.82 / Edition 2024, then missing
userspace-header constants in `strace_maps.cc`. The current lock selects exact
Rust **1.99.1**; older 1.82 guidance below describes the preserved first attempt.
Resolve header compatibility before the next baseline build. No native/runtime
validation occurred. [Saved evidence and resume guide](../artifacts/cloudlab-2026-11-09/README.md).

## Selected source (2026-11-03)

Junction upstream `main` resolved to
`306b7d1b428b884c5b5bfe0461459e0570800eea` (`uintr: fix bug in stackswitch mode`,
committed 2025-11-13). It is checked out locally at `vendor/junction`, detached
and unchanged. The reconstructible checkout is ignored by the artifact repo;
[junction.lock.json](../junction.lock.json) records its commit/tree, six direct
submodule gitlinks, and the Caladan/glibc patch-set hashes.

This completes **source selection**, not the Linux build. No submodule dependency
installation or compilation has run on the Mac. Recursive dependency versions,
patched source trees, package/toolchain state, and binaries will be captured on
the allocated CloudLab node.

## Build host

For the first compile, allocate **one physical `c6525-25g`** node, Ubuntu 24.04
x86_64, up to four hours. `d6515` is the proposal's fallback. Leave Xen and VNC
disabled. The owner is arranging the allocation and will provide its SSH command.
Ubuntu 24.04 is an initial choice inferred from the pinned source's package list
and Noble chroot script, not a verified host result.

Do not touch NIC binding, core allocation, or launch a scheduler merely to
compile. The later smoke/echo run will need a separate runtime configuration.

## Recreate the checkout

From this artifact repository, locally or on the Linux host:

```sh
bash scripts/checkout-junction.sh
```

An optional first argument selects another destination. The script refuses local
changes or a different origin, fetches the exact SHA if missing, and detaches at
that revision. It does not install dependencies or initialize submodules.

On CloudLab, stage `junction.lock.json` and `scripts/` together in a project
directory, then use a separate source directory, for example:

```sh
cd ~/junction-wait-recv/project
bash scripts/checkout-junction.sh ../junction
```

These paths are a proposed remote layout; no such remote directory has been
created yet. The owner subsequently requested implementation before the build:
native changes now live in a separate worktree and preserved patch. See
[the prototype procedure](wait-recv-v1.md). Preserve the upstream build as its
own baseline; never hide modifications in the disposable baseline checkout.

## Prepare prerequisites and run logged phases

First inspect OS/kernel, architecture, available disk/RAM, sudo access, and
kernel headers. The upstream installer compiles `ksched`, so headers for the
**running kernel** are needed. Install ordinary prerequisites on the fresh build
node if absent: Git, curl/wget, CA certificates, build tools, and matching kernel
headers. Record the actual package versions.

The pinned upstream CI uses Rust **1.82**, so the initial build uses **1.82.0**
rather than the README's floating nightly. Install it with the official Rust
installer or existing `rustup`, without replacing unrelated user toolchains.
There is no checked-in `junction-ctl/Cargo.lock`; new crate resolution might
need a compatibility adjustment. Preserve the first failure and any generated
lockfile, then record a justified toolchain/dependency change if required.

After prerequisites and Rust are available, from the staged artifact project:

```sh
bash scripts/build-junction.sh ../junction ../build-evidence/initial install
bash scripts/build-junction.sh ../junction ../build-evidence/initial build
```

The first phase runs the audited upstream dependency installer; it installs
packages, initializes submodules, applies official patches, and builds private
dependencies/kernel module. The second runs the upstream Release build with
snapshot samples disabled. Neither phase starts `iokerneld` or changes NIC setup.
The wrapper refuses non-Linux/non-x86_64 hosts and nonmatching source, records
before/after metadata, preserves command and logging exit status, and verifies
source inputs. Use a fresh evidence directory for retries so logs survive.

## What counts as a successful build

- Installer and build command exit codes are zero; evidence capture and source
  verification also succeed.
- The actual Junction/submodule/patched tree state matches the intended inputs.
  `git am` commit IDs can vary between installs; compare official patched tree
  hashes as well as retaining actual HEADs.
- Compiler, Rust, repository-local CMake, Cargo.lock, Corrosion and GoogleTest
  commits/trees, package inventory, build configuration, and binary hashes are
  preserved. GoogleTest is fetched by tag and has no resolved commit in the
  current lock; record and compare its actual checkout between variants.
- `build/junction/junction_run`, `lib/caladan/iokerneld`, and private glibc outputs
  exist and are the intended Linux binaries. Check `install/bin/ld.so`
  explicitly: pinned CMake uses its presence to enable the private interpreter
  and only prints a message when it is absent. Inspect the recorder's individual
  probe outcomes and missing/error fields; recorder exit zero alone is not a
  successful build.

Compilation alone is not a runtime test or an echo baseline result. Running the
binary, validating scheduler/network configuration, and exercising an echo
service are subsequent steps. Avoid upstream `scripts/test.sh --dry-run` as a
passive probe: the pinned script can still stop a scheduler.

Copy build evidence back to the artifact repository/persistent storage before
the allocation expires, then update handoff state and verified procedures.

## Separate native build sequence (reviewed 2026-11-09; not executed)

After the baseline succeeds, use a second pristine checkout for the native
variant. Keep the baseline build and its evidence intact.

1. Recreate the pinned source with `scripts/checkout-junction.sh`, then use
   `scripts/build-junction.sh SOURCE EVIDENCE install` while this second
   checkout's top-level source is still pristine. This retains the installer's
   logging and installed-dependency verification.
2. Verify the preserved native patch's SHA-256 and base against
   `patches/junction/wait-recv-v1.json` and `junction.lock.json`. Apply that patch
   directly with `git apply --check`, then `git apply`, in the installed second
   checkout. Mark the five new sources intent-to-add, as listed in
   [apply-wait-recv.sh](../scripts/apply-wait-recv.sh), for complete diff capture.
   Use an absolute patch path when running Git with `-C`.
3. Preserve and reuse the successful baseline's generated
   `junction-ctl/Cargo.lock` before the native build. Keep Rust `1.99.1`, Release
   mode, disabled snapshot samples, package versions, and actual compiler
   selection matched. Pinned CMake prefers GCC 13 over GCC 12 when both exist;
   inspect the recorded compiler paths. Keep separate configured build trees.
4. Record before/after metadata with `scripts/record-build.py` and run upstream
   `bash scripts/build.sh` in the native checkout with the same toolchain
   environment. Preserve the command, output, build and logging exit statuses,
   and patch/lock copies. The guarded baseline build helper rejects native
   changes and remains baseline-only.
5. Compare `git diff --binary --ignore-submodules=all HEAD` with the preserved
   patch hash. Compare installed recursive dependency trees and fetched
   Corrosion/GoogleTest revisions separately against the baseline; official
   patched submodule commit IDs can differ while their trees match.

The convenience `scripts/apply-wait-recv.sh` is for a fresh **pre-install**
checkout. Its checkout step rejects an installed tree's officially patched
Caladan/glibc submodules. Do not invoke it after dependency installation or
reset those submodules to satisfy its guard. The sequence above uses direct,
checksum-verified patch application after the guarded install.

Only after compilation and inspected runtime setup, discover tests with the
repository's CTest in `build/junction`. The native test registrations are
`wait_recv_core_test_native` and `wait_recv_test_junction`. Exercise the latter
again with `EXTRA_JUNCTION_FLAGS=--stackswitch`; retain skipped cases as well as
failures. The 2026-12-01 Ubuntu 24.04.5 run exercised both entry modes and
an external TCP reset. [Actual runtime receipts](../handoff/results.md#r003---native-tcp-validation-on-cloudlab-2026-12-01).

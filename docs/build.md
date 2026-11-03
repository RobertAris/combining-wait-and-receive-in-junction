# Fixed-revision build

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
- Compiler, Rust, repository-local CMake, Cargo.lock, Corrosion commit, package
  inventory, build configuration, and binary hashes are preserved.
- `build/junction/junction_run`, `lib/caladan/iokerneld`, and private glibc outputs
  exist and are the intended Linux binaries. Check and record them explicitly.

Compilation alone is not a runtime test or an echo baseline result. Running the
binary, validating scheduler/network configuration, and exercising an echo
service are subsequent steps. Avoid upstream `scripts/test.sh --dry-run` as a
passive probe: the pinned script can still stop a scheduler.

Copy build evidence back to the artifact repository/persistent storage before
the allocation expires, then update handoff state and verified procedures.

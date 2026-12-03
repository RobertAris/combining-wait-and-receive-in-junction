# First CloudLab build session — 2026-11-09

Historical progress through **20:16 UTC**: dependency installation and installed-source
reverification succeeded; the first Junction compile failed on Rust dependency
compatibility. Retry preparation was then active; the final disposition is below. This is not a runtime or performance
result. Owner explicitly approved the explained baseline/native build and test
plan, including dependencies; routine steps need no additional project permission.

## Resources and exact inputs

- User-supplied SSH targets: `jahnke@amd114.utah.cloudlab.us` and
  `jahnke@amd112.utah.cloudlab.us`. User-reported expiration: 15:48 New York on
  this date, interpreted as **20:48 UTC**. No reservation was created or extended.
- Read-only inventories at approximately 19:56 UTC: Ubuntu 22.04.2, kernel
  `5.15.0-198-generic`, AMD EPYC 7302P (16 cores / 32 threads), about 125 GiB RAM,
  matching running-kernel headers, sudo without a password, roughly 56 GiB free
  disk. ConnectX-5 devices are present; backend performance readiness is untested.
  [Raw inventories, commands and initial SSH failures](../../scratch/readiness-2026-11-09/cloudlab-inventory.json).
- `amd114` is the build node; no initial `iokerneld` was running. `amd112` has
  only been inspected. No NIC binding, scheduler, runtime setup or test yet.
- Remote root: `/users/jahnke/junction-wait-recv/`; staged artifact files in
  `project/`, unchanged pinned Junction in `junction-baseline/`, logs in
  `build-evidence/`. The interrupted directory-creation attempt had not created
  the directory; the resumed setup confirmed this before creating it.
- Root artifact HEAD `b7ab766d707d41efb95bbb064ff7587874485692` plus preserved
  uncommitted work. [Staging manifest](../../scratch/readiness-2026-11-09/cloudlab-staging-manifest.json)
  records tar SHA-256 `a02949ec444643b338cc28968c85d97ac6abc1360bfe7e0e4ff08389ce691c55`.
  Junction base remains `306b7d1b428b884c5b5bfe0461459e0570800eea`; native patch
  remains `3b3c675b1d1689d4b4a67125aaa9af0ae04c483df71fb5a2947f8189fb49f8c8`.

## Completed commands and observed failures

1. Staged archive hash verified; pinned checkout succeeded. Recursive
   `git submodule update --init --recursive --jobs=8` exited zero in about 71 s.
2. Inspected upstream installers, Caladan dependency targets and kernel-module
   Makefile before installation. `bootstrap-install.sh` installed Rust 1.82.0
   using the retained official installer, then ran the logged project installer
   with `CC=gcc-12`, `CXX=g++-12`, `RUSTUP_TOOLCHAIN=1.82.0`, and a 25-minute cap.
3. `baseline-initial/install-exit-code.txt` is **0**. The wrapper as a whole
   exited **1** because its original source verifier rejected the official PCM
   nested patch commit. This failure remains preserved, not relabeled a pass.
4. Corrected `scripts/verify-junction.py`: after validating Caladan's official
   patched tree, derive RDMA-core/DPDK/PCM base gitlinks and exact patch-file
   sets from that tree, validate their patched trees, and accept only those
   three recursive deviations. SPDK remains pristine: Junction patch 0002
   disables the entire SPDK build/patch block. Unexpected patch files and source
   changes still fail. Implementer owned only this file; reviewer accepted it;
   the lead read **32 passing fixture assertions**. [Evidence](../../scratch/readiness-2026-11-09/verifier-validation/task-record.md).
   New script SHA-256: `3f05795723fe4681f6d88e42e3e4bc0d0ed4c8a12c6052aa3eb92673263ed9d7`.
5. Uploaded the corrected verifier separately, preserved its old remote copy,
   and reran installed-source verification: **passed**. `continue-baseline-build.sh`
   then ran the unchanged guarded build helper with a 15-minute cap.
6. `baseline-build-initial/build-exit-code.txt` is **2**. Cargo 1.82 cannot parse
   the selected `smawk 0.3.3` manifest because it requires Edition 2024. C++
   compilation progressed but this is a failed whole build. Original command,
   lock, metadata, resolved files and full output remain in `build-evidence/`.
   A newer stable Rust toolchain is being installed; its exact version must be
   recorded before a matched baseline/native retry.

## Evidence and next actions

Original remote logs include `checkout.log`, `submodule-fetch.log`,
`dependency-build-audit.json`, `runtime-setup-audit.json`, `bootstrap-install.sh`,
`bootstrap-install.log`, `baseline-initial/`, `installed-source-recheck.log`,
`continue-baseline-build.sh`, `baseline-build-continuation.log`, and
`baseline-build-initial/`. They must be copied to local runtime storage before
expiration; no local copy of these remote build logs is claimed yet.

Next: freeze the compatible Rust version and Cargo.lock, retry the baseline;
then use a separate native checkout with matched dependencies. After successful
builds, use inspected no-UINTR/TUN setup and direct CTest for bounded correctness
checks, retaining skips and timeouts. TUN results are development evidence only.
Do not infer echo baseline completion, CPU savings, or latency from compilation
or upstream throughput-smoke output. Stop owned runtime jobs and preserve all
evidence before the allocation expires.

## Final disposition — stopped at owner request

Rust stable resolved to 1.99.1 and that exact version was installed/selected in
`junction.lock.json`. The retry exited 2 on missing userspace-header constants
in `junction/syscall/strace_maps.cc`. Both failures and original configuration
are preserved. No native build, runtime setup or test was started. All jobs
finished and the SSH shell closed. Evidence was copied into the repository;
use the [saved-session guide](../../artifacts/cloudlab-2026-11-09/README.md).
The earlier statement that remote logs had not been copied is superseded.

### Backup correction

The remote archive transfer was incomplete (19,061,760 / 24,825,428 bytes) and
was stopped. Its original partial bytes are retained. Streaming recovery saved
192 complete files, including both full build logs, final errors, after-build
metadata, generated Cargo.lock and CMakeCache. All six required-resume-file
checks passed. The full private-binary backup is not complete. The current
[saved-session guide](../../artifacts/cloudlab-2026-11-09/README.md) and recovery
manifest supersede any earlier statement implying a fully copied archive.

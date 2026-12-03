# Gotchas and operational notes

Observations dated 2026-11-03. Upstream observations concern the branch versions
inspected during setup; recheck the chosen revision before executing commands.

## Native reconstruction helper expects pre-install source (2026-11-09)

`apply-wait-recv.sh` invokes `checkout-junction.sh`, which rejects submodule
changes, including the official Caladan/glibc patch commits produced by a
successful install. For the first native Linux build, install dependencies in
a second pristine checkout using the guarded build helper, then apply the
checksum-verified native patch directly. Follow the
[reviewed sequence](../docs/build.md#separate-native-build-sequence-reviewed-2026-11-09-not-executed);
preserve the unchanged baseline and compare dependency trees separately.

## Pending TCP dials pass the prototype's state guard (2026-11-09)

The 2026-12-01 regression reproduced this behavior on the original runtime.
The revised runtime rejects a definite pending dial. Outbound callers must
confirm handshake success before registration when the dial has already
terminated. [Regression evidence and contract](results.md#r003---native-tcp-validation-on-cloudlab-2026-12-01).

`TCPSocket::Connect` assigns `kSockConnected` before a nonblocking connection
finishes. `wait_recv` registration currently uses that state alone, so the
connected-only precondition is not fully enforced. Initial server validation
can use accepted sockets. A controlled Linux pending-dial regression/fix must
also preserve EOF/reset reporting on previously established connections. This
is a source-review finding; its runtime consequences have not been measured.

## The Mac is the preparation environment

The current host reports `Darwin arm64`. Upstream Junction documents Linux on
modern x86 Intel/AMD processors, GCC 12 or later, and Ubuntu-oriented installation
scripts. Keep local editing/documentation separate from a verified Linux execution
target. See [ONBOARD.md](../ONBOARD.md) and [procedures.md](procedures.md).

## The installer can alter dependencies and the host

The inspected [install.sh](https://github.com/JunctionOS/junction/blob/main/scripts/install.sh)
runs `sudo apt` and recursive dependency setup. Its
[install_caladan.sh](https://github.com/JunctionOS/junction/blob/main/scripts/install_caladan.sh)
uses a forced submodule update followed by `git am` to apply Junction patches.
Rerunning around local Caladan work can overwrite changes or encounter patch state.
Inspect the pinned scripts and preserve work before installation or reinstallation.
Do not use upstream installer scripts as a harmless environment probe.

## Test discovery may still stop a scheduler

The inspected [test.sh](https://github.com/JunctionOS/junction/blob/main/scripts/test.sh)
configures the machine and starts/stops `iokerneld` through `sudo`. Its final
`sudo pkill iokerneld` is unconditional, including the nominal dry-run path.
Inspect the chosen script before use on a shared node; do not assume `--dry-run`
is read-only or safe alongside someone else's scheduler.

## Dependency HEAD is not the full runtime provenance

Junction patches its Caladan submodule during setup. Capture Junction and submodule
commits, applied patches, and dirty changes when recording a build or result.
Inspect the actual patched TCP path before making ownership or buffer-lifetime
claims. See [provenance.md](provenance.md).

## Proposal dates do not establish progress

The proposal lists October deliverables and a November measurement target. The
repository inspection on 2026-11-03 found proposal/course artifacts, not evidence
of completed builds, code, or measurements. Reconcile the schedule in
[state.md](state.md) and [open-questions.md](open-questions.md); do not mark past
milestones complete merely because their target dates have passed.

## TUN/TAP results answer a narrower question

The proposal reserves TUN/TAP for development and correctness. Its performance
plan uses a fixed CloudLab server/client pair and NIC backend. Do not combine
measurements from these environments into a single comparison or attribute backend
differences to `wait_recv`. Record actual hardware and follow the
[experiment plan](../docs/experiment-plan.md).

## Readiness and TCP request boundaries need explicit handling

The proposal explicitly anticipates stale readiness, partial/fragmented/coalesced
requests, pending bytes before FIN, resets, and unregister-before-close. A successful
read is not proof that one full request arrived; a ready event is not proof that a
receive will succeed. These remain test requirements until verified. Record failures
and their evidence in [results.md](results.md), without presenting planned fixes as measured behavior.

- **2026-12-01 compact module rebuild.** The first runtime kit included
  working prebuilt modules but omitted Caladan's `iokernel/pmc.h`. A clean
  unprivileged rebuild from that archive failed on the include. The v2 kit
  adds the exact tracked header. After transfer from the Mac into a fresh
  directory both modules rebuilt with the morning kernel's vermagic. A
  different evening kernel still needs its own compatibility check.
  [Failure](../artifacts/cloudlab-2026-12-01/morning/evidence/evening-restore/module-build/build.log)
  and [successful rebuild](../artifacts/cloudlab-2026-12-01/morning/evidence/evening-restore/module-build-v2/build.log).

- The same-node TAP rehearsal, the Linux fast-echo peer, the broader
  scheduler configuration and the physical two-node DPDK deployment have
  different costs. Keep their results in distinct study directories. A
  completed workload can fall well short of its offered rate. Check raw
  arrival timing, achieved rate, drain and queue depth. [R007](results.md#r007---diagnose-overload-and-qualify-the-light-load-client-2026-12-01).
- Perf samples printed with a non-user mode under `cycles:u` retain their
  observed mode classification. Unresolved symbols remain in the total
  period weight. Report their overlap and both roles' loss/throttle records.
  [Verified profile reader](../artifacts/cloudlab-2026-12-01/morning/profile-reader-review/integration.json).

## Userspace and kernel compatibility are separate

The Noble host binary requires newer libc and libstdc++ symbols than Jammy supplies. Pick the appropriate userspace kit, then check the running kernel's modules and installed guest interpreter separately. Compiling against 5.15.0-198 headers records a module ABI. Guest tests to date ran on the 6.8.0-149 morning kernel. [Compatibility scope](results.md#r009---ubuntu-2204-compatibility-and-upstream-network-regression-2026-12-01).

## Later precision period and node closure (2026-12-02)

Preserve intended-arrival timestamps when comparing tails. In the repeat, two of the three 4-KiB contrasts reversed median p99 direction under a release or final-write clock. Both periods used the same host pair. [Clock results](results.md#r025---same-host-temporal-repeat-of-the-precision-comparison-2026-12-02). The final server rollback retained 34 pre-existing 2-MiB hugepage files of unverified ownership. Its partial disposition coexists with a complete client restoration and hash-verified off-node custody. [Host outcomes](../artifacts/cloudlab-2026-12-01/pair-329924/custody-closed.json).

At 4 KiB one borrowed return often covered one TCP segment and took three batches to finish an echo. A delay applied at every return changes service work per request. Compare per-batch results to the separate per-completed-frame control. The retained 1,792 byte allocator slot describes one live application loan. [R027](tasks/2026-12-02-original-final.md).

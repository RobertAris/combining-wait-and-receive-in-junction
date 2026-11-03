# Gotchas and operational notes

Observations dated 2026-11-03. Upstream observations concern the branch versions
inspected during setup; recheck the chosen revision before executing commands.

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

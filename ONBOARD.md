# Getting started

## What to read

1. [README.md](README.md): question, scope, people, deadlines, and repository map.
2. [handoff/INDEX.md](handoff/INDEX.md) and [state.md](handoff/state.md): current
   evidence and next action.
3. [Experiment plan](docs/experiment-plan.md): proposed semantics, correctness,
   fair baseline, and measurements.
4. [Procedures](handoff/procedures.md) and [gotchas](handoff/gotchas.md) before
   building, testing, or changing a machine.

Use the original proposal/course PDFs when a requirement is ambiguous. The
handoff summarizes them; it does not silently revise the submitted proposal.

## Starting an AI Lab session

On the Mac with the shared AI Lab kit installed, open this repository as the
workspace and use the VS Code terminal:

```sh
ailab models
ailab start --intelligence max
ailab start --intelligence high
ailab start --cloud-only
ailab day build
ailab day review
```

Choose one session command for the task; these are alternatives, not a sequence
to run in full. `ailab start` reads `.ai-lab/project.json`, root `AGENTS.md`,
the brief, and the existing `handoff/` state. The global kit supplies current
roles and coordination rules; this repository supplies scientific constraints.
Substantive coding uses the cloud implementer. Qwen is only for precise,
independently checked packets through `ailab`; concurrent editing workers need
separate worktrees and file ownership. The lead integrates and checks combined
work. See `~/.local/share/ai-lab-kit/WORKFLOW.md` and
[project workflow](codex_workflow.md). These commands do not reserve CloudLab
resources.

This systems project has no local model-training command or training adapter.
If a future local training task is added, verify its actual interpreter and
command before documenting it, and use `ailab compute --wait 300 -- <argv>` or a
compatible `ailab train` adapter so Qwen is unloaded and AI Lab-managed local
jobs wait for the compute slot. Manual Ollama/notebook processes are outside
that coordination.

Root `AGENTS.md` supplies persistent project instructions; details are linked
on demand. A useful first request is:

> Read the project guidance and handoff index. Summarize the verified state,
> identify the next task, and carry it out within the authorized scope.

For a specific task, name its observable outcome, for example:

> Trace the pinned Junction readiness and TCP receive paths. Record exact source
> locations and propose the smallest copied-buffer wait_recv integration.

Start a fresh `ailab start` session after adding or changing persistent
instructions so they are discovered at startup. See the
[official AGENTS.md guide](https://learn.chatgpt.com/docs/agent-configuration/agents-md).
The project notes remain usable without the global kit, but AI Lab launch and
compute coordination depend on its installation on that machine.

## Execution environment

CloudLab is confirmed by the owner on **2026-11-03**. The proposal targets two
`c6525-25g` nodes (client/server), with `d6515` as a fallback. Recheck
[hardware inventory](https://docs.cloudlab.us/hardware.html) and availability
before reserving; these are proposed resources, not an active allocation.

The course guidelines say to register with a Penn email and join
`CIS-7000-fa26`. Account approval, current membership, SSH access, node image,
and persistent storage have not been checked. Do not put private keys or account
tokens in this repository.

Upstream currently documents Linux on modern x86 hardware, GCC 12 or later,
Ubuntu-oriented installers, and a dedicated ConnectX-5-or-later NIC for the
preferred backend. The local host is macOS/arm64. Use it for editing; establish
the actual Linux build on CloudLab. Upstream guidance is
[here](https://github.com/JunctionOS/junction#readme); re-read it at the selected
revision before installing anything.

## First implementation session

1. Verify access and choose the CloudLab image/hardware. Record OS/kernel,
   compiler, CPU/NIC, storage, and backend without secrets.
2. Recreate the fixed Junction checkout from `junction.lock.json`; see
   [the build procedure](docs/build.md). Record recursive submodule/patch state
   after installation in [provenance](handoff/provenance.md). The first native
   variant is already preserved separately; see [prototype details](docs/wait-recv-v1.md).
3. Inspect the pinned installation and testing scripts. They use privileged
   machine setup and can overwrite dependency state or stop `iokerneld`.
4. Establish a clean upstream build and smoke test before modifying it. Save
   command output, configuration, exit status, and exact revision.
5. Run an end-to-end epoll echo baseline and trace the readiness/receive path.
   Document the commands that actually worked in [procedures](handoff/procedures.md).
6. Replan the old October milestones around the 75% outcome and the
   **2026-11-24** measurement target before attempting the full sweep.

When working on a remote checkout, verify it has this guidance available or
points back to this artifact repository. A separate Git root does not guarantee
these parent instructions will be discovered. Avoid diverging copies of handoff
notes; keep this repository as their shared home.

## Ending a session

Follow [codex_workflow.md](codex_workflow.md). Leave the next person or fresh chat
a command or precise next action, its expected outcome, and any blocker. Record
where experiment artifacts were persisted before releasing expiring nodes.

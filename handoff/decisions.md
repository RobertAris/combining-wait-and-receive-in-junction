# Decisions

## D1 - Shared Codex project context (2026-11-03)

Use one root `AGENTS.md`, onboarding, and shared handoff notes. Adapt the reference
template's evidence/provenance/update practices to this systems project.

Reason: this checkout begins as a single project, and routine corrections must
remain easy. Per-person duplicate context, project locking, and per-file
permission bookkeeping do not fit the current workflow. Actual Codex sandbox
controls remain authoritative. No global configuration was changed.

## D2 - CloudLab and HTML progress updates (2026-11-03)

Owner explicitly selected CloudLab as proposed and an offline HTML update page
for instructor Josh Fried. This confirms the target, not an allocation or
permission to reserve nodes, change host configuration, or publish the page.

Alternative considered: another Linux host; Markdown-only updates. Keep source
documents and detailed evidence in the repository, with the page as a concise
human-facing progress summary.

## D3 - Copied-buffer scope first (proposal, recorded 2026-11-03)

The submitted scope uses a native copied `wait_recv`, one reader per socket,
owning-thread close, bounded batches, and existing TCP/scheduling/send paths.
The app wrapper is part of the full evaluation and isolates integration from
interface packaging. Zero-copy spans with explicit release are the 125% tier.

Reason: obtain a working change and interpretable experiment before adding
buffer-lifetime and receive-window-credit complexity. This records the proposal,
not a newly implemented API or a claim that all details are settled.

## D4 - Preserve original proposal and course artifacts (2026-11-03)

Do not revise the original PDF/DOCX or erase old milestone dates as part of
collaboration setup. Record actual state, revised plans, and their reasons in
the handoff. A submitted milestone is a target, not completion evidence.

## D5 - Fixed upstream source and first build (2026-11-03)

The owner authorized beginning the fixed-revision build. Select upstream `main`
as resolved on 2026-11-03: `306b7d1b428b884c5b5bfe0461459e0570800eea`.
Keep an unchanged detached checkout at ignored `vendor/junction`, with a tracked
source/dependency/patch manifest in `junction.lock.json`. This preserves the
artifact repository's purpose without copying the entire upstream tree into it.
Native implementation still needs a preserved branch/fork or exported patch.

Start with the pinned CI's Rust 1.82.0, Release mode, and no snapshot samples.
Capture generated Cargo.lock and actual compiler/package versions. A dependency
compatibility adjustment must retain the initial failure and its explanation.
Compare Caladan/glibc patched trees, since `git am` committer metadata can change
their HEADs across identical installations.

The owner will allocate the first CloudLab node and send its SSH command. One
node is sufficient for compile work; the two-node measurement setup comes later.
No remote installer, reservation, or build was started during source preparation.

## D6 - Begin prototype before CloudLab build (2026-11-03)

The owner explicitly asked to start the first `wait_recv` implementation now and
prepare design questions for Josh. This supersedes waiting for a working baseline
before writing any native code; it does not waive baseline/runtime validation.

Use isolated branch/worktree `wait-recv-v1` at `worktrees/junction-wait-recv`,
preserve `vendor/junction` unchanged, and export all nine changed/new files into
`patches/junction/wait-recv-v1.patch` with hashes. No commit/push was made.

Provisional v1 choices: separate fd-backed wait-set, retained connected-TCP
references, direct PollSource observations, one nonblocking copied read/socket/
call, FIFO deferral, at most eight 16-byte records, caller-provided byte budget,
microsecond timeout, one terminal EOF/error record, creating-thread/process use.
The public C header uses existing context gateway 453 and private dispatch slot
511, which fits before the VDSO. It does not use a raw pthread-style shim entry
without syscall/signal context, nor an epoll/recv wrapper as the native path.

These are reviewable implementation choices, not instructor-approved final API
design. See [prototype details](../docs/wait-recv-v1.md) and
[meeting questions](../docs/josh-meeting-2026-11-03.md). Linux integration,
reset injection, and performance remain unverified; the first local validation
record is in [results](results.md).

## Recording future decisions

Add a dated ID, decision, evidence/reason, rejected alternative, and consequences.
For a reversal, retain the original entry and mark it superseded by the new ID.
Record substantive API/evaluation deviations here and raise scope changes with
the instructor when needed; routine documentation fixes require no lock/unlock.

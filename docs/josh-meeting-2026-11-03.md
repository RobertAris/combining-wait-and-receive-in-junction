# Questions for Josh Fried

Prepared **2026-11-03** for the first copied-buffer `wait_recv` prototype.
The native source is implemented, but the Linux build/runtime and performance
evaluation are pending. Ten portable queue/deadline tests pass; this is not yet
evidence of a working end-to-end Junction service.

## 1. Is this the right native integration boundary?

**Ask:** Should the experiment use a separate registered wait-set consuming
`PollSource` notifications directly, or extend the existing epoll object with a
receive operation? Is the existing Junction function-call context gateway the
appropriate first entry mechanism for B7?

**Current choice:** a separate fd-backed wait-set retaining TCP socket references;
one native call returns copied data, avoiding an epoll-event array and per-ready
fd resolution. It uses the existing context gateway and private dispatch slot
511, preserving signal/stack handling rather than inventing entry assembly.

**Recommendation:** keep this minimal safe entry for the first measurement. If
profiling shows entry cost dominates, discuss a dedicated native entry later.
This decision affects what mechanism the project claims to improve.

## 2. Is the restricted ownership/lifetime contract sufficient?

**Ask:** Is one owning thread, one reader per connected TCP socket, stable buffers,
and unregister-before-close an acceptable semester scope? Must ownership be
enforced globally, and do fd duplication, concurrent close, fork, or snapshots
need support?

**Current choice:** enforce the creating thread/process for native calls, reject
socket aliases within a set, retain sockets until unregister, and require
caller discipline across other sets/readers. Cross-thread close and fork/snapshot
semantics are excluded; arbitrary bad application pointers are outside the API.

**Recommendation:** keep the stated scope while proving correctness, and avoid
general descriptor lifecycle changes unless required for a valid experiment.
Retained references can delay actual socket destruction, so close semantics must
be explicit rather than accidentally inherited from epoll.

## 3. Are the batch and terminal-event semantics appropriate?

**Ask:** Should there be exactly one record per socket per call, FIFO rotation,
one nonblocking read capped by a byte budget, and one terminal EOF/error record?
Should a terminal registration remain silent, or require a different rearm model?

**Current choice:** at most eight records, no waiting to fill a batch, one record
per socket (protects its single buffer), unread data requeues, stale readiness
preserves the deadline, and EOF/errors silence the registration until removal.
Call-level interruption returns EINTR unless useful results are already present.

**Recommendation:** retain these rules and apply them to the wrapper/control as
well. Ask explicitly whether these restrictions make the comparison misleading
or leave out an important Junction use case.

## 4. What should isolate and explain the CPU saving?

**Ask:** Does the proposed three-way comparison isolate the intended mechanism
well enough, and which counters/profiles would make a positive or negative
result convincing? Should the full sweep prioritize registered-set size, active
connections, or load first if time is short?

**Current choice:** tuned epoll/recv, equivalent application wrapper, and native
copied wait_recv share batch/buffer/byte budgets, framing, sends, timeout and
terminal rules. Report application CPU time per completed request separately
from network/iokernel CPU, plus p99 from intended arrival time.

**Recommendation:** first obtain the 75% echo result and profiles showing time
in readiness delivery, descriptor/refcount handling, copy/receive, and TCP. Keep
baseline tuning credible; do not attribute gains from changed batching or omitted
work to native integration. Zero-copy stays deferred.

## Concrete checks to mention

- No Linux build or performance number is available yet; ask for any known-good
  image/revision/build advice if setup fails on the proposed CloudLab hardware.
- Real TCP integration tests are written. Reset injection may need an external
  Linux peer because the current socket backend lacks SO_LINGER; signal and
  stack-switching runtime behavior also remain to be checked.
- Original October milestones are past. Agree on revised dates protecting the
  75% outcome and the proposal's **2026-11-24** measurement target.

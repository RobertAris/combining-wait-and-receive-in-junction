# Study files

Create a new study directory for each calibration, rehearsal or performance
matrix. `study.json` holds `schema_version` (1), `purpose` (development or
performance), `backend` (tap or dpdk), the integer `seed` for trial order,
and an ordered `cases` list. Each item specifies `id`, `block` (one-based),
`variant` (direct, wrapper or native), `registered`, `active`, `size`,
`rate` (requests per second), `warmup` and `count` (request counts).
Trials with matching block, registered, active, size and rate form a three-way
comparison. The saved order is authoritative for reruns.

Before measured trials, save the verified machine, source, workload, NIC and
frequency settings in the study directory. Record baseline-only load
calibration and the client scheduling-lag check separately. Keep each attempted
case under `runs/<id>/`. An optional attempt suffix requires an explicit
decision about which attempt to include. Preserve the failed first attempt.

| Relative path in a case | Evidence |
|---|---|
| `case.json` | Exact copy of the scheduled case |
| `execution.json` | Actual commands, placement, client and server exit codes, times, errors |
| `client/requests.csv` | Per-request intended, send and completion timestamps and status |
| `client/summary.json` | Connection count, load, payload, phase counts and client errors |
| `client-resource.txt` | Linux client elapsed, user and system CPU and exit status |
| `server/server.log` | Unfiltered runtime and guest output including the guest JSON record |
| `server/host.json` | Process identities, timestamped tick samples and runtime/iokernel CPU |

Plot per-run nearest-rank p99 from intended arrival. Compute guest event-loop
CPU and each Linux process CPU per validated measured request. Show achieved
throughput, failures and client send lag alongside the primary measures. Retain
separate results for every trial and pair within a block. A performance
comparison requires the captured hardware path. Label TAP figures as development.

### Client pacing and analysis compatibility

D10 client rows precede release-time instrumentation. Their positive
selector waits identify the legacy pacing mode. D11 adds `release_ns` when
the client handles each intended arrival and declares `spin` or `selector`
in the client configuration. A study must compare the same pacing mode and
instrumentation within each paired block and aggregation. For a complete
D11 trial, compute nearest-rank p99.9 of release minus intended, p99 of
completion minus release, the difference between intended- and release-based
p99, and p99 of completion minus final send. Keep the intended-arrival p99
primary. Report phase thread CPU fraction and maximum outstanding requests
per connection. An older run retains its measured primary values and leaves
the new client diagnostics unavailable.

Successful scheduled phase rows have the status `ok`. If a producer
supplies top-level or per-phase status counts, preserve them and reconcile
with the matching CSV scope. For an optional teardown summary the successful
status is `ok`. Any positive failure count, including idle EOF or a missing
acknowledgment, disqualifies the whole trial. Host sampler intervals and
tick resolution accompany the CPU values. Schedule durations remain fixed
across offered rates even though the resulting request counts vary. Plot
those rates on the same axes for a given payload, registered/active counts,
pacing mode and durations.

### Optional compiled generator and profiling

A study can select `generator: c-poll-v1`. The runner then starts
`fast_client.py` with the Linux library `libwrphase.so` next to it. Its
summary records the library path and SHA-256 and preserves the D11 spin
timestamps. The data path and all socket barriers are common to the three
server variants. A missing generator field selects the historical Python
client. The Python cap is one million requests combined. The compiled cap
is four million per phase and five million combined. Retain the source and
binary hashes so a changed generator, pacing mode, or compiled library is
identifiable in the recorded data.

Dedicated profile repeats save a separate `profiles/<case>/` directory with
the clock witness, verified window, perf captures, decoded samples and
capture return codes. Periodic `/proc` samples stay under the case's
`server/` directory. A retained sample belongs to the case only when its
process identity matches and its timestamp is strictly inside both causal
bounds. Keep runtime and iokernel results separate and report interior CPU
as a fraction of elapsed time. [Clock-window evidence](../artifacts/cloudlab-2026-12-01/morning/studies/profile-cut-verified/).

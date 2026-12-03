# Evening CloudLab run, 2026-12-01

The server runs one Junction event loop. The second node runs the Linux
load generator. The Mac drives both over their management SSH connections
and keeps the evidence. The morning studies used a one-node TAP backend. On the physical pair, the primary guest used hardware queue steering. The verified light comparison and saved deployment are indexed in the [session record](../artifacts/cloudlab-2026-12-01/pair-329924/README.md).

## Restore

1. From the two supplied manifests, record the project allocation, node type,
   image, expiration, and which experiment interfaces share a link. Check SSH
   and noninteractive sudo on each. Keep the two hosts' management routes.
2. Use the [morning checkpoint](../handoff/tasks/2026-12-01-morning.md) and
   [runtime kit](../artifacts/cloudlab-2026-12-01/morning/evening/runtime-portable-v2.tar.zst).
   Select that Noble kit on a compatible Ubuntu 24.04 host. For Ubuntu 22.04,
   use the [Jammy kit](../artifacts/cloudlab-2026-12-01/morning/evening/runtime-jammy-portable.tar.zst)
   with its matching private loader and verbs libraries. Its returned iokernel and both guests ran together under Jammy glibc 2.35 on the morning 6.8 kernel. The study tools passed with Jammy Python 3.10. Its modules also compiled against 5.15.0-198 headers.
   An evening server on 5.15 still requires a fresh module and runtime check.
   Copy the selected kit and its `.sha256` file to an empty directory on the server.
   The Noble builds embed `/users/jahnke/junction-20261201-morning`. Restoring at
   that exact path preserves the guest defaults and the verbs libraries'
   search paths. On the Linux server run `sha256sum -c runtime-portable-v2.tar.zst.sha256`
   before `tar --zstd -xf runtime-portable-v2.tar.zst`. Complete source/build
   archives are in the Mac's [backups directory](../artifacts/cloudlab-2026-12-01/morning/backups/).
3. Record `uname -r`, `lscpu`, tool versions, `modinfo -F vermagic` for the
   restored kernel modules, and `ldd` for the runtime and iokernel. The
   cached binaries used `-march=native` on an EPYC 7302P. Match the CPU
   feature set and kernel ABI. Rebuild the modules with the evening running
   kernel's headers if needed. The complete kit includes the pinned
   `iokernel/pmc.h` dependency. Both module sources rebuilt cleanly
   on the morning kernel. [Exact clean build](../artifacts/cloudlab-2026-12-01/morning/rebuild-kit-module-v2.sh). A different CPU class calls for compatibility
   tests or matched builds on the new server. The full build recipes and
   retained Cargo.lock cover that path. [Actual host dependencies](../artifacts/cloudlab-2026-12-01/morning/evidence/runtime/host-dependencies.txt).
4. If relocating the runtime, set both `--interpreter_path=<tree>/install/bin/ld.so`
   and `--glibc_path=<tree>/install/lib/` on Junction. Set the restored
   `baseline/lib/caladan/rdma-core/build/lib` as `LD_LIBRARY_PATH` **inside**
   the scoped iokernel launch, and verify the actual mappings. The iokernel
   depends on the matching `libmlx5`, `libibverbs` and `libmana`.
   [Rehearsal commands](../artifacts/cloudlab-2026-12-01/morning/rehearse-compact.sh).

The remote client controller invokes GNU `/usr/bin/time -v`. Check that path, `python3`, `taskset`, `timeout`, `sha256sum` and `tar` on the assigned roles. On each host check `ip` and `ethtool` for link capture. On the server also check `zstd`, `modinfo` and kernel-matched headers before the module build, then resolve the actual `ldd` output from the chosen kit. The collected profiles require a working `perf` for the running kernel. Record actual versions and any installed packages alongside the deployment.

## Identify the data plane

Use `geni-get client_id`, `geni-get control_mac`, and the experiment
manifest to identify interface names, MACs, allocated IPv4 addresses and
link membership. Keep only needed non-secret fields in the study evidence.
On each host inspect the following with the actual addresses and interfaces.

```bash
ip -br -4 addr
ip -d link
ip route show default
ip route get "${SSH_CONNECTION%% *}"
ethtool -i "$DATA_IF"
readlink -f "/sys/class/net/$DATA_IF/device"
lspci -Dnnk -s "$SERVER_DATA_BDF"
```

Resolve VLAN, bond and bridge lower devices before selecting a PCI function.
The data BDF must belong exclusively to the allocated experiment interface.
The current Caladan path sends untagged Ethernet IPv4 and ARP. A switch
access VLAN that presents untagged frames can carry the experiment. A
host-facing tagged trunk requires an independently verified treatment before
this binary can use it. [CloudLab control network](https://docs.cloudlab.us/control-net.html)
and [DPDK mlx5 driver](https://doc.dpdk.org/guides-25.03/nics/mlx5.html).

The Linux client keeps its experiment address. Use an allocated spare IPv4
for the guest, or transfer the server's assigned data address from its Linux
experiment interface to Junction after recording the original address and
routes for restoration. Verify that the address has one owner. On the client,
`ip -4 route get "$GUEST_IP"` must select the experiment device and its
assigned source address. Set the guest's `host_addr`, `host_netmask` and
`host_gateway` for that LAN. Use the real port MAC and verify peer ARP.
Do not copy the morning TAP address or interface names to the evening pair.

## Start the server backend

Inventory existing schedulers, modules, huge pages, free memory and running
work. The audited `baseline/lib/caladan/scripts/setup_machine.sh nouintr`
changes the module, huge-page reservations and system settings on the
exclusive server. It requests 5,192 two-MiB pages per NUMA node. Verify
resulting module/device/page state. Keep the mlx5 kernel driver attached.

For compatible AMD hardware, the pinned iokernel accepts the following
argument order. Substitute the verified baseline root, NIC-local CPU list
and physical BDF. Preserve one iokernel binary and PID through the comparison.

```bash
sudo -n env LD_LIBRARY_PATH="$BASE/lib/caladan/rdma-core/build/lib" \
  "$BASE/lib/caladan/iokerneld" ias nobw noht no_hw_qdel numanode -1 \
  "$SERVER_CPU_LIST" nicpci "$SERVER_DATA_BDF"
```

Record `lscpu -e=CPU,NODE,SOCKET,CORE,ONLINE`, NIC NUMA node and local CPU
list, driver/firmware, speed, MTU and CPU frequency governor/min/max/boost
policy. Retain the scheduler's actual control/dataplane CPU assignments.
Use the same one-kthread configuration, frequency policy and core allocation
on every variant. Pin the client to its selected CPU. Require the iokernel
log to identify the mlx5 hardware driver, expected physical MAC and port.
Use verified 64-byte and 4-KiB echo replies, client route/neighbor, and
before/after physical-port counters to establish the path during smoke.
Keep capture/profiling outside the main timed repetitions. On each Linux
host use the verified experiment interface, peer address and SSH management
peer address for both the before and after snapshots.

```sh
python3 bench/capture_link.py --interface "$DATA_IF" --peer-ip "$DATA_PEER_IP" \
  --management-ip "$MANAGEMENT_PEER_IP" --output "$NEW_SNAPSHOT"
```

Compare the raw routes, driver/BDF and hardware byte/packet counter deltas
with the allocated path and guest smoke. A software device can have Linux
link counters while exposing no hardware port statistics. The morning TAP
record retained precisely that failure. [Linux field rehearsal](../artifacts/cloudlab-2026-12-01/morning/evidence/physical-capture-rehearsal/).

## Measure

Use the [frozen protocol](../benchmark/protocol.md) and [raw study layout](../benchmark/study-layout.md).
Run a baseline-only light-load calibration on the actual pair and record
client scheduling lag, CPU use, completed counts and drain. Freeze the
chosen rates per payload, then execute five interleaved blocks. Prioritize
64 registered and eight active sockets at both payload sizes. For the full
sweep, vary registered count (64/256), active count (1/16/64) and offered
rate independently. Preserve invalid or unfinished cases with their reasons.
Save each run to the Mac before extending the matrix. Compute p99 from
intended arrival and report guest, host runtime and iokernel CPU scopes
separately. The afternoon hosts, physical backend and measurements remain to
be verified on arrival.

### Workload size and calibration

The morning generator used a pinned client CPU, a fixed open-loop arrival
grid and continuous socket polling. On a separate-core Linux echo control,
all 30 short trials at rates from 100 to 25,000 requests/s completed. At
60,000 requests/s with 4-KiB frames, both original peer-control repetitions
hit an outstanding-queue limit during warm-up. The Linux echo peer itself
used about 1.38 seconds of CPU during a 2-second 40,000-requests/s
measurement. These observations describe the morning setup. Recheck client
capacity on the physical pair before attributing a limit to Junction.
[Recorded controls](../artifacts/cloudlab-2026-12-01/morning/calibration/headroom-control.csv).

Take a baseline-only doubling series at both payloads, beginning at 1,000
requests/s. For the light-load pilot, choose the first rate with a complete
trial, negligible backlog, and a separate fast-peer control that can sustain
at least 1.25 times the proposed rate. Examine release-minus-intended and
send-minus-release distributions along with intended-arrival p99. Record
the chosen rates and timing tolerance before comparing the three variants.
Use median, min and max over complete matched blocks and retain individual
runs. A saturation claim additionally needs a plateau across higher offered
rates, client capacity at those rates and evidence identifying the limiting
server resource.

For the full registered/active matrix, use the allocation's actual remaining
time. Three rates, two payloads, six connection conditions, three variants
and five repeats require 540 trials, or 5 h 15 min of guest traffic alone at
35 s per trial. SSH setup and teardown, probes and profiling add time.
Retain completed matched cells if the reservation ends during the sweep.
The initial eight-active pilot is the first priority.

## Fixed placement for the evening pilot

Choose three online logical CPUs from distinct NIC-local physical cores.
Let their numeric ordering be A, B, C. Pass the ascending list A,B,C to
Caladan, and launch only the iokernel under `taskset -c A,B`, preserving
its private RDMA library environment. Use one maximum runtime kthread,
one guaranteed and zero spinning with LC priority. On the morning restored
runtime, all DPDK control helpers had singleton affinity on A, the dataplane
on B and the attached guest on C. Save each process's full TID list with
PSR and `Cpus_allowed_list` during the pilot and record background work on
these cores and their siblings. Choose the client CPU on its own physical
host independently. Select common supported frequency bounds for all
participating CPUs and their siblings and record boost state. Save prior
values before writing any policy and restore them on departure.
[Rehearsed placement and frequency policy](../handoff/decisions.md#d13---fix-cpu-placement-before-physical-calibration-2026-12-01).

## Qualify the client on the allocated link

Before transferring the server data address to Junction, run the Linux
multiworker echo peer on the server's assigned experiment IP. Leave its
management route in place. The calibrated ports are ordinary TCP sockets.
Pick distinct NIC-local worker cores, keep the client on its selected core
on the other node, and verify the interface and route at both ends. The
server's set of allowed CPUs must include every worker CPU passed to
`--worker-cpus`. The peer forks one worker per active socket and records
each worker's actual affinity, bytes, elapsed and CPU nanoseconds. Retain
its summary alongside the client's raw timestamps. On both Linux hosts install the same verified [53-member study-tools archive](../artifacts/cloudlab-2026-12-01/morning/evening/study-tools-evening-v2.tar.gz) under the
chosen role root. While the server's Linux interface owns its allocated
experiment address, establish the fast-peer controls. If Junction needs
that same address, transfer ownership only after finishing the controls.
Record the switch port, hardware MAC, route and NIC-local CPU assignments.

Use the [actual morning control configuration](../artifacts/cloudlab-2026-12-01/morning/calibration/paired-ssh-controls/configs/control-b1-s64-python-q1250.json)
as a field reference. On the Mac, create a new configuration per repetition
with both allocated SSH destinations, role roots, server experiment IP,
actual worker and client CPUs, unique study key and port. Record the order
and qualification criteria before running the controls. For a 1,000/s light
candidate use 1,250/s, 6,250 warm-up and 37,500 measured arrivals. Repeat
three times per payload and generator. The controller waits for peer readiness,
records the executed remote commands, then downloads five raw files including
per-request timestamps and per-worker counters.

```sh
python3 bench/run_peer_control.py --config "$CONTROL_JSON" --output "$NEW_CONTROL" --dry-run
python3 bench/run_peer_control.py --config "$CONTROL_JSON" --output "$NEW_CONTROL"
python3 bench/qualify_controls.py --candidate-rate 1000 --output "$NEW_RESULT_JSON" \
  "$REPETITION_ONE" "$REPETITION_TWO" "$REPETITION_THREE"
```

Retain each attempted repetition. An eligible group has complete replies,
the prescribed throughput reserve and acceptable shift between intended-
and actual-release latency. Inspect outstanding work and release lag. The
qualifier can match the controller's endpoint observations. The independent
link evidence establishes which physical network carried the traffic.
Freeze one generator and each payload's offered rate for the primary pilot.
With five seconds warm-up, 30 measured and the 1.25× reserve, the full
controls fit at candidate rates up to 22,856/s for Python and 106,666/s for
the compiled path. These limits follow from the one-million total Python
rows, four-million compiled rows per phase and five-million compiled total.
Use the ceiling of the reserve rate before multiplying by the durations.
A row-limit rejection supplies no measurement of machine capacity.
[Morning qualification and selection](../artifacts/cloudlab-2026-12-01/morning/calibration/paired-ssh-controls/qualification.json).

## Freeze rates and use the allocation

Reserve the first 30 unprofiled comparisons for the eight-active pilot. After the pilot, prioritize the sustainable intermediate-rate comparison and its longer measurement window in [D19](../handoff/decisions.md#d19---prioritize-the-physical-pilot-and-a-resolvable-cpu-comparison-2026-12-01).
At five seconds of warm-up and 30 seconds of measurement, these require
17.5 minutes of traffic plus setup and evidence transfer. Record the actual
per-trial wall time to budget the full sweep.

Use direct-only probes to bracket the throughput knee for each payload.
Check the one-active and 64-active extremes when choosing a common offered
rate grid for 64 and 256 registered connections. Start at the qualified
light rate. Double offered load, then probe inside a wide bracket if the
client still has demonstrated reserve. For a three-point grid retain the
light point, an observed interior point near the geometric midpoint, and
an upper point supported by the baseline probes. If the highest observed
point remains client-limited or no plateau is observed, label the measured
range accordingly. Include overload and timeout receipts even where a
validated p99 or CPU/request cannot be calculated.

Record the chosen grid, calibration attempts, seed, repetition order and
priority before running the three variants. If remaining time cannot cover
all cells, reserve time for five matched repetitions of each selected cell
and both payloads before adding more cells. Report paired differences for
CPU and p99 together. If p99 changes cross zero across blocks, report the
observed variation and leave the direction uncertain.

## Execute the frozen pilot and explain its costs

Run the planner on the Mac against an unused study directory. The following
command uses the proposal's light pilot if both sizes qualified at 1,000/s.
Set `GENERATOR` to the selected engine and archive the qualification
decision and deployment beside the generated schedule. The balanced planner selects five distinct orders out of six within each payload/load/connection setting. Each variant precedes each competitor in two or three blocks.

```sh
python3 bench/plan_study.py --output "$STUDY" --purpose performance --backend dpdk \
  --generator "$GENERATOR" --registered 64 --active 8 --rate64 1000 --rate4096 1000 \
  --reps 5 --variant-order balanced --warmup-seconds 5 --measure-seconds 30 --seed 1112026
python3 bench/run_study.py "$STUDY" --deployment "$STUDY/deployment.json" --dry-run
python3 bench/run-by-case.py bench/run_study.py "$STUDY"
python3 bench/analyze.py "$STUDY" --output "$NEW_ANALYSIS"
```

The [morning deployment](../artifacts/cloudlab-2026-12-01/morning/studies/restricted-light-tap/deployment.json)
illustrates the JSON structure. Use a unique study key, `dpdk`, distinct SSH
destinations, actual absolute role directories, guest IP, config, iokernel
PID, available port range and pinned client CPU. Compare completed, failed,
and paired counts with the schedule. Save route observations and experiment-
port counters either side of the pilot. Archive the raw study, including
failed trials, before moving to the next grid.

Collect explanatory profiles in a separately scheduled series. Copy the
tools to a fresh server profile root with its own `bench/` and runtime paths.
There, copy the clean `bench/observe_server.py` to `bench/observe_unprofiled.py`
and install `bench/trace-wrapper.py` as `bench/observe_server.py`. Keep the
primary deployment pointed at the original observer. Set the profile study's
`server_root` to the secondary deployment and its extra `profile_root`
to a new directory containing `attach-perf.sh` from the tools bundle.
Use five seconds warm-up and twelve seconds measured with this collection
recipe. The dedicated server captures runtime and iokernel separately.

```sh
python3 bench/run-profile-series-v2.py bench/run_study.py bench/profile_witness.py "$PROFILE_STUDY"
python3 bench/summarize_profile.py --case "$PROFILE_STUDY/runs/$CASE" \
  --profile "$PROFILE_STUDY/profiles/$CASE" --output "$FRESH_CASE_SUMMARY"
```

Use the proven interior interval, raw event periods and tick brackets.
Keep unresolved and non-user samples and loss counters in the export.
The sampled runs have their own study identifiers and are excluded from
the unprofiled CPU and latency series.

The restricted morning pilot occupied 24 minutes 6 seconds including controller
and platform bookkeeping for 30 cases. At that observed pace a 540-case
physical sweep would require roughly 7 hours 14 minutes before qualification,
profiling, and final transfer. Recompute the time budget using the evening
hardware and its actual expiration after the first complete block.

### DirectPath requirement following the physical pilot

Verify the guest network path as well as the host NIC. A DPDK mlx5 scheduler and bidirectional physical counters can coexist with a software-forwarded guest. The upstream guest log explicitly warns against benchmarking with DirectPath disabled. On the approved pair, the separate configuration adds `enable_directpath qs`. Both matched binaries select the kernel-bound ConnectX-5 by the scheduler's PCI identity and use verbs queue steering. Log the enabled state, PCI BDF, queue-steering selection, validated bytes and port counters. Check for iokernel warnings about forwarded IP packets. Capture guest hardware receive and send activity in a separate instrumented smoke. Use the uninstrumented guest for CPU and p99. The as-allocated Linux control network and MTU remain the same. [D23](../handoff/decisions.md#d23---use-verified-guest-directpath-queues-for-performance-2026-12-02).

### Reproduce the compiled client and its timing treatment

The physical light pilot used the Python client. For the subsequent compiled-client treatment, the phase ABI name alone is insufficient to identify a run. The original and revised libraries both report `c-poll-v1`. Compare the SHA-256 recorded by the running client against the study's frozen library receipt. The revision uses `-DWR_PHASE_SCHEDULED_POLL=1`. Its exact GCC invocation, both source digests, old and new library digests, and Linux validation logs are preserved. On new nodes, rebuild against the target userspace, run the socketpair and timing fixtures, freeze the resulting SHA, and repeat the separate Linux reserve and direct-only calibration. Record the new boot IDs, interface identities, checked queue activity and CPU placement. The existing launch and restoration helpers bind to the December allocation's particular boot IDs and paths. [Deployment commands and checks](../artifacts/cloudlab-2026-12-01/pair-329924/client-poll-revision/linux-deployment.json), [client treatment decision](../handoff/decisions.md#d25---resolve-the-client-timing-failure-at-256-registered-connections-2026-12-02) and [isolated scheduler launch](../artifacts/cloudlab-2026-12-01/pair-329924/isolated-scheduler.py).

The selected scheduled-poll source snapshot and server-independent reference binaries can be restored exactly. The original scheduled source SHA-256 starts with `4b20db13`; the physical Linux library starts with `9a8e6093`. The later sparse candidate passed its functional checks and failed the timing screen for both-size use. Its source and binary are archived separately. [Exact scheduled source used for the physical binary](../artifacts/cloudlab-2026-12-01/pair-329924/client-sparse/phase_engine-before.c), [Linux build receipt](../artifacts/cloudlab-2026-12-01/pair-329924/client-poll-revision/linux-deployment.json) and [alternative treatment screen](../artifacts/cloudlab-2026-12-01/pair-329924/client-sparse/initial-screen.json).

### Resume after a laptop disconnect

On the December 2 pair, the lead stopped new launches, let the active guest and client finish, mirrored both role directories and verified the remote SHA-256 manifests against the Mac. The independently checked run prefix ended after 326 trials. Each completed case already had its raw timestamps, server accounting and command exits. The remote rollback timers stayed armed while the Mac travelled. [Pause receipts and remote file counts](../artifacts/cloudlab-2026-12-01/pair-329924/owner-pause-20261202T1516Z/README.md).

On return, the lead verified the live allocation and boots, the scheduler PID and start ticks, two consecutive idle workload observations, the actual compiled client hash, the frozen source hashes and the order of recorded cases. The original grid controller then skipped the completed cases and admitted the next scheduled case. A pause between arms adds a time gap to that particular comparison. Record which arm crossed the gap and retain its primary outcome. A changed allocation or scheduler instead starts a separately identified physical study with its own data-path and client qualification. [Verified resumption](../artifacts/cloudlab-2026-12-01/pair-329924/owner-pause-20261202T1516Z/resume-preflight.json) and [split-triplet analysis](../handoff/decisions.md#d34---account-for-the-pause-inside-one-workload-block-2026-12-02).

### Resuming on a later scheduler in the same allocation

The main grid and both runtime profile series used scheduler PID 244320. After the owner extended the session, the operator returned the server's experimental address to Linux, checked both peer routes, and started a new scheduler on the same boot. PID 597877 acquired the same CPU and guest network configuration. A separate hardware-queue test observed both receive and successful transmit in each of the three guests. After a brief network interruption, the operator verified both boots and idleness, checked the scheduler's PID, start ticks and executable, and rehashed the compiled client. Direct 64 B and 4 KiB smoke trials then validated 10,000 measured echoes before the supplemental higher-load probes. The planned temporal replication uses its own scheduler and queue-activity records. [Queue checks](../artifacts/cloudlab-2026-12-01/pair-329924/owner-pause-20261202T1844Z/queue-confirmation.json), [reconnection checks](../artifacts/cloudlab-2026-12-01/pair-329924/owner-pause-20261202T1844Z/resume-preflight.json) and [two-size smoke](../artifacts/cloudlab-2026-12-01/pair-329924/extension-20261202/smoke-accepted.json).

## Completed allocation and offline reproduction

The measured allocation closed on 2026-12-02. Use its [final host and custody record](../artifacts/cloudlab-2026-12-01/pair-329924/custody-closed.json) when comparing a new allocation. The [release guide](../artifacts/release-2026-12-02/README.md) and [regeneration commands](../report/README.md) reproduce the completed study offline.

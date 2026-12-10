# Reproducing the wait-and-receive study

The commands below run from this `reproduction/` directory. The included inputs are sufficient to regenerate the final report, slides, paper figures and profile table offline. The reference environment used Python 3.13, NumPy 2.3.5, Matplotlib 3.10.7, and TeX Live 2025 with pdfLaTeX, Latin Modern, booktabs, geometry, microtype, amsmath, graphicx and hyperref.

## Report, slides and figures

```sh
out=$(mktemp -d)
python3 -B papers/rebuild_figures.py "$out/figures"
cmp "$out/figures/output-sha256.json" papers/figure-sha256.json
make -C papers wait-recv
python3 -B presentation/build.py "$out/slides.pdf"
cmp "$out/slides.pdf" ../wait-recv-slides.pdf
```

The renderer produces five paper figures, a supplemental precision figure and the Memcached profile table. `cmp` checks all seven against their reference digests. The Makefile compiles the [manuscript](report/dec03/initial-project-updated-paper.tex) with the archived figure and table files and writes `wait-recv.pdf` beside the slides. To regenerate the four-page echo sweep linked from the report, run the following in the same shell.

```sh
SOURCE_DATE_EPOCH=0 python3 -B report/plot_physical_grid.py \
  artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-grid/analysis/summary.csv "$out/echo-sweep.pdf"
cmp "$out/echo-sweep.pdf" report/figures/qs-grid-grid.pdf
```

## Which measurements support each result?

| Question | Evidence |
|---|---|
| How did native, direct epoll and the application wrapper compare? | [540 original trial rows](artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-grid/analysis/runs.csv) · [CPU and p99 in 36 workloads](artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-grid/joint-cpu-latency.json) |
| Where did the event-loop CPU saving go? | [Runtime and poller denominators](artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-precision/cpu-scope-percent.json) · [Second-server replication](artifacts/cloudlab-2026-12-06/echo-330544/analysis/precision-5blocks-summary.json) · [Fixed-period profile attribution](report/dec06/echo-audit/categories.csv) |
| Where did the echo server fall behind? | [Two-sender trial ledger](artifacts/echo-saturation-330544/results/trials.csv) · [16-frame window trials](artifacts/echo-saturation-330544/results/supplement-16-trials.csv) · [Matched three-way results](artifacts/echo-saturation-330544/results/paired.json) |
| How did Memcached behave as load rose? | [One-sender trials](artifacts/cloudlab-2026-12-06/allocation-330544/analysis/trials.csv) · [Two-sender held service boundary](artifacts/cloudlab-2026-12-06/ending-330544/analysis/service-bracket.json) · [Overload and timeouts](artifacts/cloudlab-2026-12-06/dual-clock-330544/analysis/completion-windows.json) |
| Which Memcached costs changed? | [Profiles, including stock Junction, and trace observations](artifacts/cloudlab-2026-12-06/allocation-330544/analysis/diagnostics.json) · [Staged epoll control](artifacts/cloudlab-2026-12-06/staged-cache-corrected-330544/analysis/results.json) · [Transport observations](artifacts/cloudlab-2026-12-06/tcp-640-330544/analysis/transport.json) |
| What happened when the application borrowed receive buffers? | [Copied and borrowed paired trials](artifacts/extension-2026-12-02/stretch-light-dec02/analysis/paired.csv) · [Per-frame delay control](artifacts/extension-2026-12-02/stretch-frame-dec02/analysis/paired.csv) · [Retention measurements](artifacts/extension-2026-12-02/stretch-retention-dec02/analysis/diagnostic-trials.csv) |

The physical echo comparison used a dedicated 25 Gb/s LAN, independent senders for the high-load confirmation, five matched blocks in the primary comparison, and latency measured from intended arrival to complete validated response. The Memcached chart in the slides uses 14 calibration receipts. The service-boundary conclusion uses a separate set of 20 held observations. [Echo study design](artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-grid/study.json) · [Memcached calibration and held design](artifacts/cloudlab-2026-12-06/ending-330544/bracket-held.json)

## Implementation

The echo server implements all three receive paths with common framing and send code. The Memcached application patch supplies the opt-in native path. The measured Junction patch reconstructs the binaries’ source edition used in the physical experiments. The corrected edition also includes the subsequent fix for a partially consumed payload carrying TCP FIN. [Echo server](benchmark/echo_server.c) · [Memcached patch](applications/memcached/memcached-waitrecv.patch) · [Measured Junction patch](patches/junction/wait-recv-v1.patch) · [Corrected Junction patch](patches/junction/wait-recv-v1.1.patch) · [Physical TCP checks](evidence/tcp-checks.md) · [Corrected Linux guest results](artifacts/echo-saturation-330544/receipts/corrected-guest-independent-readback.json)

These checks use a C/C++ toolchain with ASan and UBSan, Git and Python. The first command obtains the upstream revision in `junction.lock.json`. A local clone containing that revision can also serve as the input to both native checks. The Memcached checks use the included hash-verified upstream source files.

```sh
work=$(mktemp -d)
bash scripts/checkout-junction.sh "$work/junction"
python3 -B scripts/check-wait-recv-patch.py "$work/junction" --measured --core
python3 -B scripts/check-wait-recv-patch.py "$work/junction" --core
python3 -B scripts/check-tcp-fin-read.py
python3 -B applications/memcached/check_patch.py
python3 -B applications/memcached/check_staged_control.py
```

To build the measured native runtime on Linux, apply `bash scripts/apply-wait-recv.sh --measured "$work/native"` to a fresh destination and follow the build instructions for the pinned upstream revision. Omit `--measured` for the corrected runtime. Repeating the physical experiments also requires a supported NIC, separate sender hardware, and the core and workload settings in the report. [Source lock](junction.lock.json) · [Upstream build instructions](https://github.com/JunctionOS/junction/blob/306b7d1b428b884c5b5bfe0461459e0570800eea/README.md) · [Original hardware protocol](https://github.com/RobertAris/combining-wait-and-receive-in-junction/blob/junction-original-2026-12-02/benchmark/protocol.md)

## Raw measurements

The December 2 release provides six downloadable archive parts and a checksum-verified restore program for the original echo, borrowing and supplemental measurements. The December 6 numerical figure inputs and held results are included here. Packet-level and perf-sample replay of that later allocation requires the separately held per-host captures. The manifests identify those captures by relative filename, byte count and SHA-256. [Original data release](https://github.com/RobertAris/combining-wait-and-receive-in-junction/releases/tag/junction-original-2026-12-02) · [Restore instructions](https://github.com/RobertAris/combining-wait-and-receive-in-junction/blob/junction-original-2026-12-02/artifacts/release-junction-final-2026-12-02/README.md) · [Cache and replication capture manifest](evidence/cloudlab-2026-12-06-role-archives.jsonl) · [Two-sender echo capture manifest](evidence/echo-saturation-330544-role-archives.jsonl)

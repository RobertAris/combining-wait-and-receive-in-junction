# Reproduce the measurements

Run commands from the repository root with Python 3.11 or newer. The plotting configuration used Matplotlib 3.10.7 and NumPy 2.3.5. The [software pins](../report/dec03/revisions.json) include the upstream commits and patch hashes.

| Finding | Measurements included in Git |
|---|---|
| Echo event-loop CPU and whole-runtime CPU with p99 | [540 run rows](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-grid/analysis/runs.csv), [paired comparisons](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-grid/analysis/paired.csv), [joint decision](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-grid/joint-cpu-latency.json) |
| Echo CPU accounting and mechanism | [Longer-trial CPU denominators](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-precision/cpu-scope-percent.json), [call-count audit](../artifacts/cloudlab-2026-12-01/pair-329924/original-mechanism-independent-audit.json), [fixed-period profile receipt](../artifacts/cloudlab-2026-12-01/pair-329924/profile-period-independent-audit/receipt.json) |
| High-rate Memcached with receive fusion | [Throughput and p99 versus offered load](../follow-up/report/figures/cache-curves.pdf), [run-level measurements](../artifacts/extension-2026-12-02/memcached-waitrecv/analysis/curves.csv), [held decision](../artifacts/extension-2026-12-02/memcached-waitrecv/analysis/decision.json), [sender comparison](../artifacts/extension-2026-12-02/memcached-waitrecv/async-sender/decision.json), [200k batching trace](../artifacts/extension-2026-12-02/memcached-waitrecv/runs/usr-diagnostic-r200000-s90571/diagnostic.json) |
| Quiet control placement for unmodified Memcached | [Frozen selection](../artifacts/extension-2026-12-02/burst/junction-focus/plans/shareh1-selection.json), [per-block data](../artifacts/extension-2026-12-02/burst/junction-focus/shareh1-cells.csv), [independent replay](../artifacts/extension-2026-12-02/burst/junction-focus/independent-held/held.json) |
| Host priority and SMT alternatives | [Host pairs](../artifacts/extension-2026-12-02/burst/junction-focus/operator-paired/cases.csv), [SMT pairs](../artifacts/extension-2026-12-02/burst/junction-focus/smt-operator/cases.csv) |

## Rebuild the headline figures

The commands below write to a new temporary directory and compare independently regenerated outputs with the copies in Git.

```sh
out=$(mktemp -d)
grid=artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-grid
cache=artifacts/extension-2026-12-02/memcached-waitrecv
placement=artifacts/extension-2026-12-02/burst/junction-focus
python3 report/joint_cpu_latency.py "$grid" "$out/grid.json"
cmp "$grid/joint-cpu-latency.json" "$out/grid.json"
python3 follow-up/report/cache_figures.py "$cache" "$out"
python3 follow-up/report/held_figures.py direct "$placement" "$out"
cmp follow-up/report/figures/cache-display.json "$out/cache-display.json"
cmp follow-up/report/figures/cache-curves.pdf "$out/cache-curves.pdf"
cmp follow-up/report/figures/junction-held.pdf "$out/junction-held.pdf"
```

Render the talk with `python3 presentation/build.py` and the two papers with `make -C papers`. The figure bytes can differ under other fonts or library versions. The run tables and decision JSON files permit comparison of the numerical results independently of the rendering.

## Replay the primary placement experiment from raw data

Download [junction-placement-raw.tar.zst](https://github.com/RobertAris/combining-wait-and-receive-in-junction/releases/download/junction-combined-2026-12-03/junction-placement-raw.tar.zst). The [manifest](placement-raw-manifest.json) gives its SHA-256 and all 674 file hashes. The archive contains the three calibration pairs and ten held pairs, including cache-only runs, verified compressor records, per-GET times, the frozen plans, source and scheduler identities, and the independent replay program. These are the inputs that program reads. Both stages have been replayed from an empty directory.

```sh
archive=/absolute/path/to/junction-placement-raw.tar.zst
printf '%s  %s\n' d829c19ce698c71909a4f7ac4dbd9e39975db82b83aa5ce929c43af72cc057bc "$archive" | shasum -a 256 -c -
checkout=$PWD
restored=$(mktemp -d)
zstd -dc "$archive" | tar -xf - -C "$restored"
(
  cd "$restored" || exit 1
  replay=artifacts/extension-2026-12-02/burst/junction-focus/independent-held
  python3 "$replay/replay.py" calibration calibration.json
  python3 "$replay/replay.py" held held.json
  cmp calibration.json "$checkout/$replay/calibration.json"
  cmp held.json "$checkout/$replay/held.json"
)
```

The [December 2 release](https://github.com/RobertAris/combining-wait-and-receive-in-junction/releases/tag/junction-original-2026-12-02) supplies the full original echo archives, binaries and restore instructions. The December 3 checkout includes the cache summaries and figure inputs. Full late-session cache request streams, ancillary campaigns and host mirrors are retained in the acquisition archive.

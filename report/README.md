# Reproduce the paper and presentation

The [final release guide](../artifacts/release-junction-final-2026-12-02/README.md)
rebuilds the final six-page paper and 17-slide presentation, including the borrowed
receive and sharded-generator figures. The commands below also replay the earlier
copied-receive figures and detailed audits.

The study manifest identifies the raw data that each figure uses. The analyzer starts from the frozen case schedules, recorded command exits, per-request timestamps, guest logs and host samples. It produces individual-trial, setting and within-block CSVs. The two fixed-core TAP studies, the forwarded physical pilot and the queue-steered physical studies each retain their own deployment and results. [Study manifest](figure-studies.json) and [raw data and archives](../artifacts/release-2026-12-02/).

From the restored project root, use Python 3 with Matplotlib. Building the paper and slides also requires `latexmk` and a LaTeX distribution with Beamer. The plotting command expects a fresh output directory and reads the raw data without modifying it.

The checked replay used Python 3.13.7, Matplotlib 3.10.7, NumPy 2.3.5, TeX Live 2025 (pdfTeX 1.40.27) and latexmk 4.86a on macOS 26.7.2 arm64. The archive tool was zstd 1.5.7. The physical experiments ran on the Linux hosts described in the deployment records.

```sh
OUT=$(mktemp -d)
python3 report/regenerate_figures.py \
    --data-root artifacts/cloudlab-2026-12-01 --output "$OUT/figures"
mkdir -p "$OUT/report/figures" "$OUT/build"
cp report/wait-recv.tex report/presentation.tex "$OUT/report/"
cp "$OUT/figures/"*.pdf "$OUT/report/figures/"
(cd "$OUT/report" && latexmk -pdf -halt-on-error -outdir="$OUT/build" wait-recv.tex presentation.tex)
```

The paper is `$OUT/build/wait-recv.pdf` and the slides are `$OUT/build/presentation.pdf`. Relative links in the distributed PDFs resolve from the repository's `output/pdf/` directory. The original completed light-load study has 30 trials, five paired blocks at each payload size and 900,000 measured echo responses. [Paper](../output/pdf/wait-recv.pdf), [presentation](../output/pdf/wait-recv-presentation.pdf), [light-load trial data](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-pilot/) and [source-checkpoint replay receipts](../artifacts/cloudlab-2026-12-01/pair-329924/publication-replays/).

## Reproduce paired differences

After restoring the data, the following commands reproduce the pilot's signed differences from its canonical trial-level tables. Each calculation pairs variants within the same workload and block. The wrapper comparison matches native and wrapper through their shared direct run. The timing calculation compares the sign of the intended-arrival p99 effect with its sign when timing starts at actual release. The canonical tables also retain final-write-origin p99. The unrounded results include the source hashes. The paired-results JSON records a fresh UTC generation time on each replay.

```sh
P=artifacts/cloudlab-2026-12-01/pair-329924
STUDY="$P/studies/qs-pilot"
OUT=$(mktemp -d)
python3 "$P/summarize-study.py" "$STUDY" --output "$OUT/paired-results.json"
python3 report/compare_wrapper.py "$STUDY" "$OUT/native-minus-wrapper.json"
python3 "$P/timing-sensitivity.py" "$STUDY" --output "$OUT/timing-sensitivity.json"
python3 report/process_cpu.py "$STUDY" "$OUT/process-cpu.json"
python3 report/joint_cpu_latency.py "$STUDY" "$OUT/joint-cpu-latency.json"
```

The joint summary pairs whole-runtime or guest CPU with intended-arrival p99. Each setting with five valid matched blocks contributes one vote to the table of median directions. A second count requires both outcomes in every individual block. [Counting rule](../handoff/decisions.md#d33---report-cpu-and-latency-together-within-each-workload-2026-12-02).

## Reproduce the mechanism diagnostics

The counters span warm-up and measurement. The histogram counts ready descriptors for epoll and delivered results for native. A separate profile run samples the same workload with the regular application binary. Its raw captures retain both process identities, clock witnesses, decoded leaf samples, loss records and original perf data.

```sh
P=artifacts/cloudlab-2026-12-01/pair-329924
OUT=$(mktemp -d)
for load in middle high; do
  counters="$P/studies/qs-batch-$load"
  python3 benchmark/replay_batches.py "$counters" "$counters/analysis/runs.csv" "$OUT/batch-$load.csv"
  cmp "$OUT/batch-$load.csv" "$counters/batch-activity.csv"
done
```

For each case with an accepted physical profile, set `PROFILE` to its directory under `qs-profile-middle/profiles/` or `qs-profile-high/profiles/`. These commands recheck the original perf data and compute the share of interior runtime sample periods attributed to functions in Caladan's network subtree. The frozen symbol catalog identifies both deployed ELF files and their source line tables.

```sh
ID=$(basename "$PROFILE")
STUDY=$(dirname "$(dirname "$PROFILE")")
CASE="$STUDY/runs/$ID"
OUT=$(mktemp -d)
python3 benchmark/summarize_profile.py --case "$CASE" --profile "$PROFILE" --output "$OUT/profile.json"
cmp "$OUT/profile.json" "$PROFILE/profile-summary.json"
python3 benchmark/attribute_network.py "$CASE/case.json" "$OUT/profile.json" \
    "$PROFILE/capture/runtime.samples.txt" "$P/network-symbols/catalog.json" "$OUT/network.json"
```

For the compiled physical studies, use the [actual scheduled-poll C source, header and Linux ELF](../artifacts/cloudlab-2026-12-01/pair-329924/mirrors/client/evidence/client-poll.UrQ5wFw6/) and [GCC invocation and source hashes](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-grid/client-library.json) for any binary reconstruction. The repository also includes a later experimental sparse-poll configuration. Each frozen trial records the library selected for that run.

## Reproduce the full physical sweep and fixed-period profiles

The 540-trial sweep uses the same three-way allocation and its own local schedule. The four-page figure includes both payloads and registration counts. Run the figure command above or rederive the independent trial-level and paired results directly from both raw copies. The latter hashes and reads the 40,275,000 measured and 20,137,500 warm-up rows and can take substantially longer than the plotting step. Use a fresh output directory.

```sh
P=artifacts/cloudlab-2026-12-01/pair-329924
OUT=$(mktemp -d)
cp "$P/owner-pause-20261202T1516Z/grid-audit/pause-receipt.json" "$OUT/pause-receipt.json"
for block in 1 2 3 4 5; do
  python3 "$P/grid-independent-audit/final/audit.py" "$P" --output "$OUT" --block "$block" || exit 1
done
python3 "$P/grid-independent-audit/final/audit.py" "$P" --output "$OUT" --compare
python3 "$P/grid-independent-audit/final/verify_all_clocks.py" "$P" "$OUT/policy-clock-verified.json"
python3 "$P/profile-period-independent-audit/audit_d32.py" "$P" "$OUT/fixed-period-profiles.json"
```

The grid uses the original scheduler and calibrated client. The later diagnostic command reads all twelve fixed-period captures, process witnesses, both raw copies and the symbol catalog, then reconstructs the sampling denominators. Each sample in the runtime series represents 200,003 periods. The original frequency-sampled diagnostic has its own replay. [Full grid audit](../artifacts/cloudlab-2026-12-01/pair-329924/grid-independent-audit/final/final-audit-receipt.json), [grid supplement](../output/pdf/wait-recv-grid.pdf) and [fixed-period audit and data](../artifacts/cloudlab-2026-12-01/pair-329924/profile-period-independent-audit/).

## Reproduce the upper-load boundary

The independent reader rebuilds the original direct ladder and the new direct and Linux reference receipts, including failed warm-ups. The closed comparison reports the result of each attribution condition, the exact client binary evidence available, and the off-node custody status.

```sh
P=artifacts/cloudlab-2026-12-01/pair-329924
CHECK="$P/boundary-independent-audit/d24-closed/audit.py"
OUT=$(mktemp -d)
python3 "$CHECK" "$P" d24-baseline "$OUT/baseline.json"
python3 "$CHECK" "$P" d24 "$OUT/boundary.json" --d24-baseline "$OUT/baseline.json"
```

[Original raw replay and eligibility decisions](../artifacts/cloudlab-2026-12-01/pair-329924/boundary-independent-audit/d24-closed/).

The [64,000/s single-stream comparison](../artifacts/cloudlab-2026-12-01/pair-329924/boundary-independent-audit/d29-closed/) has six complete arm orders. Its raw-data replay reconstructs CPU, three latency origins, achieved rate, dispatch bins and the full per-millisecond write histogram for each trial.

```sh
P=artifacts/cloudlab-2026-12-01/pair-329924
OUT=$(mktemp -d)
python3 -B "$P/boundary-independent-audit/d29-closed/audit.py" "$P" d29 "$OUT/high-stream.json"
```

## Reproduce the two precision periods

The original study used five blocks at each payload. The later study used six, on the same hosts with a fresh hardware-verified scheduler. The figure regeneration command above calculates each period's original-source tables and draws the signed native-minus-direct differences in separate groups. The earlier pilot tables and figures are also regenerated.

For the later study's three pairwise contrasts, run the released summarizer against the archived schedule, client ELF receipt and canonical tables. The separate raw auditor reads the timestamp rows, process ticks, clocks, hardware-queue witnesses and role copies. It compares block deltas with both the canonical tables and the released summarizer. Use fresh scratch locations.

```sh
P=artifacts/cloudlab-2026-12-01/pair-329924
STUDY="$P/studies/qs-precision-repeat"
OUT=$(mktemp -d)
python3 -B report/precision_replication.py "$STUDY" "$OUT/paired-period.json"
python3 -B "$P/precision-repeat-independent-audit/d36_raw.py" "$P" qs-precision-repeat \
  --final --helper "$PWD/report/precision_replication.py" --output "$OUT/raw-audit"
```

The distributed set includes the [seven-page paper](../output/pdf/wait-recv.pdf), [13-slide presentation](../output/pdf/wait-recv-presentation.pdf), [full grid](../output/pdf/wait-recv-grid.pdf) and [comparison of the two longer periods](../output/pdf/wait-recv-precision-periods.pdf). The seven-study replay checks 21 trial, summary and paired CSVs. The [release guide](../artifacts/release-2026-12-02/README.md) contains the clean-restore verification.

The [seven-study replay receipt](../artifacts/cloudlab-2026-12-01/pair-329924/publication-replays/20261202T222023040594Z/verified.json) records the 21 table hashes and the distributed document hashes. The [page and link verification](../artifacts/cloudlab-2026-12-01/pair-329924/publication-reviews/20261202-final/distribution.json) binds the regenerated documents to the independent publication review.

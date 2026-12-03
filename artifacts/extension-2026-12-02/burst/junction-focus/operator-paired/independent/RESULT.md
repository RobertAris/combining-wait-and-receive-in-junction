# Five paired Junction operator comparisons, 2026-12-03

**Accept the completed comparison and its negative deployment verdict.** Stock Junction with the compressor as a Linux `SCHED_IDLE` process delivered **215.88 verified input MiB/s** (sample SD 0.39) while shared-control Junction with the compressor in a guest delivered **198.05 MiB/s** (SD 3.95). Both met the cache SLO in all five co-running trials. The mean paired guest-minus-host difference was **−17.83 MiB/s** with a paired 95% bootstrap interval **[−20.11, −13.90]**. All five differences favored host placement. The two-sided exact sign sensitivity was 0.0625. Use the observed magnitude and interval for this workload and host pair without generalizing to new hardware or workloads.

The common denominator was each block's stock Linux CPU2 dedicated rate, averaging 216.06 MiB/s. The mean normalized guest-minus-host delta was **−0.08253**, with 95% interval **[−0.09309, −0.06430]**. The frozen practical superiority verdict required that both endpoint lower bounds clear 0 MiB/s and +0.10 host-dedicated equivalents and that all cases qualify. Qualification passed and both lower-bound criteria failed.

| Seed | Actual arm order | Linux host MiB/s | Guest MiB/s | Host dedicated MiB/s | Guest dedicated MiB/s | Guest minus host MiB/s |
|---|---|---:|---:|---:|---:|---:|
| 79401 | Host then guest | 216.024 | 195.853 | 216.253 | 195.289 | −20.171 |
| 79402 | Guest then host | 216.222 | 196.056 | 216.044 | 195.558 | −20.166 |
| 79403 | Host then guest | 215.833 | 195.952 | 215.649 | 195.779 | −19.881 |
| 79404 | Guest then host | 215.230 | 205.034 | 216.220 | 195.039 | −10.195 |
| 79405 | Host then guest | 216.095 | 197.359 | 216.142 | 196.458 | −18.736 |

| Cache condition | Whole-window all-GET p99 range, µs | Protected-overlap all-GET p99 range, µs |
|---|---:|---:|
| Linux host worker co-running | 152.022–157.286 | 153.360–166.508 |
| Linux host arm foreground alone | 132.088–159.584 | 131.300–155.771 |
| Shared-control guest worker co-running | 129.081–154.995 | 129.288–161.530 |
| Shared-control guest arm foreground alone | 151.787–158.654 | 151.645–166.524 |

All 20 foreground trials each scheduled and completed 96,000 requests with 96,000 external hit-counter increments and no errors, misses, evictions, or timeouts. The full runs achieved 4,000 GET/s. The protected windows achieved 3,999.91–4,000 GET/s with no failures. Co-running first-position p99 was 135.997–140.062 µs whole and 137.053–143.598 µs protected for the host arm, and 130.931–138.579 µs whole and 129.527–146.517 µs protected for the guest arm. First full-write pacing stayed at or above 99.9833% whole and 100% protected. First pre-send release pacing stayed at or above 99.9917% whole and 100% protected. Client group and guest worker signals were null, and the host supervisor and child exit codes were zero.

## Pairing, workload identity and time accounting

- Independently regenerated each 96,000-row schedule from its seed and verified the raw schedule bytes in all four cache trials of that block. Checked raw request SHA-256, per-row timestamp origin and schedule fields, client boot and ELF, and server receipt hashes. Realized client origins and completions followed the alternating arm order with no overlap. On both arms, actual dedicated timing was before the cache trials in odd blocks and after them in even blocks. All ten dedicated tests shared their arm's scheduler incarnation, with conservative clearances of 3.463–8.880 seconds.
- The same physical CPUs 2, 3 and 4 were charged. The stock arm's poller was on CPU3, control threads and the Linux worker were on CPU2, and the Junction foreground was on CPU4. In all five shared-control arms, the poller and control threads were on CPU3, the foreground sampled on CPU2, and the Junction worker sampled on CPU4. All 40 foreground samples per arm inside worker spans showed these placements. All 1,600 co-running Linux worker placement samples were CPU2/SCHED_IDLE and all 740 co-running shared guest samples were CPU4. This is a comparison of two deployment configurations on the same machine. The data do not isolate an intrinsic host/guest runtime cost because both context and physical application placement changed.
- Each worker used the same archived ELF and mapped zlib 1.3. Deterministic corpus reconstruction made all 64 intended 64 KiB inputs. On the Mac, those records compressed and decompressed to exact byte matches with zlib 1.2.12. Their expected cumulative compressed lengths matched **15,834 of 15,834** worker CSV samples across all 20 worker runs, representing 536,271 completed units. The physical run's pinned C worker advances the count only after compression, decompression, and byte comparison. Every archived receipt, work CSV, and terminal summary was checked. Physical runs retained verified counts and lengths, without raw compressed or restored payloads for a second independent per-byte check.
- Useful throughput uses all verified input bytes over launch through confirmed exit. That entire interval was enclosed in the mapped window between the foreground's first and last successful full writes. Protected cache latency uses the tighter interval between live samples and excludes requests that complete outside the conservative bound. The guest verifier separately bounds its work CSV against the earlier empty-/proc observation when available. Substituting that earlier timestamp for the rate denominator in a sensitivity check raised guest throughput by 0.98 MiB/s on average and left the paired mean deficit at −16.85 MiB/s.
- The context-specific dedicated means were 216.06 MiB/s for Linux and 195.62 MiB/s for the guest. Co-running rates averaged 99.92% and 101.24% of their respective arm-specific dedicated rates. Those percentages describe headroom within each execution context. The absolute MiB/s and common Linux denominator provide the cross-context comparison.

**Operator guidance.** For a worker that can run directly on Linux and a deployment matching the tested budget and SLO, the stock CPU2 `SCHED_IDLE` option delivered more verified work in every pair. If the worker must run inside Junction, the Linux placement does not satisfy that requirement and the all-Junction comparison is the relevant one. Five pairs on a single physical pair leave uncertainty about other operating points.

## Replay and provenance

The outer campaign ran 01:47:59.638–02:02:13.152 Eastern on 2026-12-03 and exited 0. Its receipt SHA-256 was `836600fc30f6c5d9bbe528cfb204a18191a0078c6fbb11976cf841f543c1b528`. The sealed plan SHA-256 was `47c0f296ab5b091b87277798968c48f8616a554ff32ac203bd0a87fda810aa8d`.

The project reducer replayed both saved output files byte-for-byte in a temporary directory. The independent reducer separately reproduced the paired absolute values, host-dedicated normalization and exact 3,125-resample percentile bounds. The independent reducer reused the pinned clock mapper. Its per-pair record includes raw and archive hashes, client origins, observed end times, counts, CPU samples, protected windows and full/overlap metrics. `audit.py` and `independent.json` are in this directory.

Producing command was `python3 -u follow-up/junction/operator_pair.py run`. Main evidence starts at `artifacts/extension-2026-12-02/burst/junction-focus/operator-paired/`. The exact closed case names begin `jf-hostcmp-b[1-5]` and `jf-guestcmp-b[1-5]` under `burst/capacity/` and `burst/services/`. Worker archives live in `junction-focus/native-control/` and `ias/guests/`, respectively. The original compressor source and build receipt are under `burst/ias/`. Junction's pinned stock source is `306b7d1b428b884c5b5bfe0461459e0570800eea`, and Caladan's baseline is `5dccc71587298ed5fce6c10238749ef685489e5c`. `independent.json` records reviewed driver hashes and per-case binary hashes.

The dedicated-order change passed all five historical host controls and rejected reversed parity in a fixture. The failure path wrote an explicit incomplete negative decision and all case-availability rows for an injected failed-status fixture. A malformed or empty screen could still mask the fallback report, but the successful closed campaign does not rely on that path. No remote commands or repository writes were performed.

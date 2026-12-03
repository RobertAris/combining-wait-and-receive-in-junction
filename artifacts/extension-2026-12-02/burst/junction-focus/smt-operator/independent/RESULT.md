# Independent replay of the SMT operator comparison

The audit reconstructed 1,920,000 correct GET completions and all five paired verified-work contrasts. All 20 service trials met the full and conservative work-overlap gates. Stock averaged 198.394 MiB/s of verified input against 196.017 MiB/s for the patched guest. Stock/patch was 1.01210, paired percentile 95% interval [1.00134, 1.03016]. This clears the prespecified 0.95 retention margin. The incremental patch gain was −1.22 percentage points of matched dedicated stock throughput [−3.05, −0.14], below the +10 point criterion.

For the deployment verdict, prefer stock when the fourth SMT context is available on the same three physical cores. Alternative admissible timing denominators retained noninferiority while including equality. Eight scheduler lifetimes served the ten held arms. Block 2 accounted for 79% of the signed throughput difference. The verified input bytes, CPU masks, scheduler process identities, connection-level GET response records, external cache counts, and independent deterministic recompression are in the accompanying JSON. Reply bytes were checked on the client. The archive stores statuses and counters.

Run `python3 replay-smt.py /path/to/project` and compare stdout to `independent.json`. No physical node is required.

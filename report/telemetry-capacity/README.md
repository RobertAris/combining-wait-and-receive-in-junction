# Telemetry capacity and foreground CPU

[Direct epoll flame graph](direct.svg) · [Native receive flame graph](native.svg) · [Six-page paper](../wait-recv.pdf)

## One record per write

Two senders replayed matched streams of 64-byte records across 64 active connections. Junction had 256 registered sockets and one foreground worker. Each trial measured five seconds of intended arrivals. Independent Linux controls had to demonstrate at least 25% reserve on each sender and in aggregate, in three repeats with the same binary and configuration.

| Offered records/s | Direct epoll validated/s | Native validated/s | Evidence |
|---:|---:|---:|---|
| 6,000,000 | 5,998,471 | 5,998,477 | Both sustained in one qualified pair |
| 7,500,000 | 7,416,415 | 7,439,311 | Both sustained in one pair. Sender reserve fell short |
| 9,600,000 | 7,572,861 | 7,638,833 | Both fell behind in one pair |

Throughput uses the conservative clock bound. At 6 million/s, guest CPU per validated record was 44.10–44.12 ns for direct epoll and 42.33–42.35 ns for native. At 9.6 million/s, 9.79–10.12 million scheduled records remained unwritten at five seconds. At most 1,021 fully written records awaited validation. Those trials leave the receiver ceiling open. [Timing and sender counts](telemetry-trials.json)

## Eight records per write

Each sender waited until the last record in a group became due and then wrote up to eight consecutive records on that socket. Both receive modes used the same sender binary within each comparison. With this arrival pattern, both sustained 19.2 million records/s in a matched scout. Three Linux controls validated 24.238 million/s. Both also sustained a 26.25 million/s scout with that sender, above its independently qualified range. A second build increased only the space reserved for per-record timing rows, from 256 to 512 MiB per shard. In three controls on that build, the lower bound on aggregate Linux validation ranged from 34.024 to 35.219 million records/s. Each sender individually cleared 16.5 million/s, qualifying a 26.4 million/s guest offer. Both modes sustained that offer and validated 29.993 million/s at a 30 million/s scout. The controls fell short of the specified margin for 30 million/s. [Grouped sender](sender_batch8.c) · [Higher-rate sender](sender_wide.c) · [Counts by trial](telemetry-trials.json)

## Confirmation at higher offers

Six fresh matched blocks compared direct epoll and native receive at each offer. The order of the two offers alternated across blocks. The two modes within each pair received identical streams. Both modes sustained **the 27.6 million-record/s offer in all six pairs**, validating about 27.593 million records/s during the five-second window. The median native-minus-direct goodput difference was **−1.4 records/s**, with an observed range of −49.0 to +46.2. Three differences favored each mode. The exact two-sided paired sign-flip test gave *p* = 0.78125. Native reduced guest-thread CPU per validated record in every pair. Clock uncertainty bounds the median saving at **2.39–2.47%**. Runtime and polling CPU are separate. [Decoded trial counts](telemetry-trials.json) · [Recalculate results](results.py)

| Offer (million records/s) | Valid direct trials | Valid native trials | Valid matched pairs | Range of per-trial lower bounds on validated throughput (million records/s) |
|---:|---:|---:|---:|---|
| 27.6 | 6/6 sustained | 6/6 sustained | 6/6 | Direct 27.59321–27.59329. Native 27.59317–27.59325. |
| 39.0 | 4/6 valid, all fell behind | 4/6 valid, all fell behind | 3/6 | Direct 35.515–36.026. Native 35.519–36.336. |

At 39 million/s, the valid trials ended the five-second window with **12.19–16.48 million records unwritten** and **0.88–1.61 million written records awaiting validation**. Four trials had missed receives at the sender NICs, leaving three complete pairs. The independent Linux controls qualified 27.6 million/s from three runs at 45.45 million commanded records/s. In every control, each sender fully wrote at least 17.25 million records/s and the receiver validated at least 17.25 million records/s from that sender. The 39 million/s offer exceeded the qualified range. The 27.6 million-record/s schedule is a common sustained offer on this sender configuration. The individual receiver ceilings and their ratio remain unresolved.

The compact replay starts from the decoded trial counts and clock bounds. The saved records identify their original captures. The higher-rate study used a [prespecified protocol](../../artifacts/telemetry-capacity/recorded-protocol.txt). The schedule and per-offer summary accompany the counts. [Held schedule](../../artifacts/telemetry-capacity/design/held.json) · [Score summary](../../artifacts/telemetry-capacity/analysis/paper-summary.json)

## Reading the flame graphs

Download either SVG and open it in a browser to zoom and search. The horizontal width shows the share of sampled foreground user cycles whose stack contains the frame. Vertical position shows caller depth. The two graphs use separate denominators.

Three separate matched five-second profile pairs at 6 million records/s yielded 3,745 direct samples and 3,701 native samples. Both modes used the production receiver with diagnostics disabled. Sampling used one interrupt per 7,000,019 user cycles. Across both modes, 385 in-window kernel-labeled samples were excluded and 179 samples fell outside the measurement window. Hardware counters reported zero lost or throttled samples. The physical call stacks reproduced byte for byte on two independent x86 hosts. Unresolved user addresses remain visible. [Per-profile counts and capture hashes](profile-counts.json)

The [one-record-per-write replay](https://github.com/RobertAris/combining-wait-and-receive-in-junction/releases/tag/tcp-telemetry-fixed-offer-2026-12-14) covers the separate 1M/s timing and diagnostic measurements.

## Echo batching

At 16,000 synchronized 64-byte echoes/s across eight sockets, the median guest-loop CPU saving for fused native receive over direct epoll rose from 2.95% with a one-socket return cap to 4.97% with an eight-socket cap. Six matched four-arm blocks on one host pair produced 24 timed trials. The median paired difference in savings was 10.204 ns/echo, with five positive blocks and an observed range of −2.241 to +26.743 ns/echo. All four arms sustained the offer. [Per-block calculations](echo-cap-summary.json) · [Trial counts](echo-cap-trials.csv)

## Reproduction

Run these commands from the repository root. The first rebuilds both SVGs from the published per-capture folded counts and verifies them byte for byte. The second verifies each matched reserve triplet from its decoded write and validation bounds, then prints the paired throughput results. The third recalculates the six-block echo interaction. Each trial includes the SHA-256 digests of its original role archives. The six private stack captures are represented here by their physical call-stack counts and capture digests.

```sh
python3 -B report/telemetry-capacity/replay.py /tmp/junction-telemetry-flames
python3 -B report/telemetry-capacity/results.py
python3 -B report/telemetry-capacity/echo.py
```

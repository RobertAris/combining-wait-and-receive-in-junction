# How the experiments fit together

The [proposal](../Proposal/B7_Junction_Research_Proposal_new.pdf) asked whether combining wait and receive could reduce server CPU per completed TCP echo without raising p99 latency. Three comparisons answer different parts of that question.

- The light-load test used eight active sockets and two message sizes. The larger grid crossed active and registered socket counts, message size and offered load. Its [540-trial summary](../artifacts/echo-grid/summary.csv) supplies Figure 1.
- At 1.2 million offered 64-byte echoes/s, the independent five-second confirmation found a median native-minus-direct difference of +0.6 echoes/s for bursts across eight sockets. Four of eight pairs favored native. The [short-window trials](../artifacts/echo-capacity/analysis/held-report/short.json) and [confirmation trials](../artifacts/echo-capacity/analysis/held-report/long.json) retain both burst patterns.
- The optional borrowed-buffer implementation delayed TCP receive credit until the application released a span. It used more guest CPU per echo than copying in all 20 matched pairs. At 4 KiB with a 50 µs hold, the median difference was +0.927 µs per echo and intended-arrival p99 rose by 164.049 µs. The [individual pairs](../artifacts/borrowed-spans/paired.csv) include the CPU and latency differences.

The [paper](wait-recv.pdf) also covers the single-worker Memcached comparisons and the separate one-way telemetry experiment. [Raw-data downloads](https://github.com/RobertAris/combining-wait-and-receive-in-junction/releases) accompany the replay instructions.

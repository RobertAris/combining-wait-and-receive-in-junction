# What does combining wait and receive save in Junction?

Robert Jahnke · University of Pennsylvania · CIS 7000

**[Read the final report](wait-recv.pdf)** · **[View the presentation](wait-recv-slides.pdf)** · [Browse the Junction implementation](junction/net/wait_recv.cc) · [Speaking notes](speaking-notes.md) · [Reproduce the results](reproduction/README.md)

`wait_recv` lets a Junction application wait for ready TCP sockets and copy their data in one call. Across 540 echo trials, it reduced median event-loop CPU in all 36 workloads against both direct epoll and an application wrapper. Five workloads also showed lower whole-runtime CPU with equal or lower p99 latency than direct epoll.

At 378,300 offered Memcached operations/s, identifiable readiness work fell from about 265 to 74 sampled cycles per reply. Each implementation used about 2.33 µs of foreground CPU per reply. With two senders, both met the 200 µs p99 target at 525,000 ops/s and exceeded it at 575,000 ops/s in all five paired blocks. The server-only throughput ceiling remains open.

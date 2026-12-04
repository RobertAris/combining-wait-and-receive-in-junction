# Seven-minute speaking notes

## 1. Junction and Caladan · 0:00–0:55

Follow the arrows up from the network card. On standard Linux, the kernel’s TCP stack processes the incoming bytes, and Memcached reads them through a socket. On the right, the same Memcached binary makes the same socket calls. Junction implements them in its library OS, and Caladan’s user-space networking handles TCP. Caladan also assigns CPU cores to the applications. Linux still hosts Junction and manages resources such as memory. We changed the receive interface in our first experiment and the placement of Caladan’s control threads in our second. [Junction source overview](https://github.com/JunctionOS/junction/blob/306b7d1b428b884c5b5bfe0461459e0570800eea/README.md)

## 2. How does wait_recv work? · 0:55–2:10

Say two clients have each sent a request. Normally the event loop calls epoll_wait, gets back two socket identifiers, then calls recv on A and again on B. We added an opt-in call inside Junction. First the application registers each connection and supplies its buffer. Then wait_recv can wait, copy the available bytes, and return a connection identifier and byte count for each buffer it filled. If just A is ready, the call can return just A. Eight is the maximum batch size. The application still parses the bytes into requests and sends the replies. The experiment asks whether avoiding those extra calls pays off for a busy server handling small requests. [Interface and examples](../docs/wait-recv-v1.md)

## 3. What did wait_recv save? · 2:10–3:50

We tested direct epoll and recv, an application wrapper with the native result format, and the native call. In five matched blocks at each of 36 echo settings, native used less median event-loop CPU than either comparator. At 32,000 four-KiB echoes/s, the three paths issued 2.405, 2.261 and 1.204 application-visible calls per echo. Only five settings combined less runtime CPU with equal or lower p99 than direct epoll. The longer 6,000/s runs show why the scope matters. The saving was 3.78% inside the loop and 0.043% across the runtime and poller. [Paired CPU denominators](../artifacts/cloudlab-2026-12-01/pair-329924/studies/qs-precision/cpu-scope-percent.json)

On the cache, we offered nine rates from 10,000 to 200,000 ops/s. At 200,000, ordinary libevent and native both achieved the offered rate. Only about 96% of full writes were on time against our 99% requirement. A separate trace showed that 38.8% of sampled waits served several sockets. The next test needs a sender that keeps time beyond the service limit and matched profiles near that limit. [Cache load sweep](../follow-up/report/figures/cache-curves.pdf) · [Evaluation plan](../report/dec03/remaining-tests.md)

## 4. Can we put an idle core to work? · 3:50–5:15

In the follow-up we left Memcached’s receive path alone. A separate client machine generated bursts of eight GETs. The server had a budget of three physical cores and one hardware thread on each. Stock Caladan kept one core busy polling the network and reserved a second for control. In quiet observations, the four control helpers together ran for less than a millisecond in roughly 27 seconds. Meanwhile, Memcached and the compressor shared the remaining core. We moved the helpers onto the polling core and made their old core available for application work. We measured whether the compressor could finish more work while the cache still met its latency target. [Placement experiment](../follow-up/junction/protocol.md)

## 5. The compressor finished 18% more work · 5:15–7:00

The compressor earned credit only after compressing a record, decompressing it and verifying every byte. With shared control it processed 196.9 MiB/s compared with 166.3 MiB/s on tuned stock. That is 18.4% more than the colocated stock job. Expressed as a share of a dedicated compressor, the gain was 15.6 percentage points, with a paired 95% interval of 14.9 to 16.7 points. Both configurations served 4,000 GETs/s and met the 200 µs p99 target in all ten paired runs. We checked latency during verified compression as well as over the full run.

The placement pays off under specific constraints. With host execution allowed, a stock Linux worker at idle priority produced 17.8 MiB/s more than the patched guest. With an extra hardware thread on an already allocated physical core, stock also matched the patched placement. These were separate comparisons on the same host pair. Use the patch for the three-thread, guest-only case with quiet control activity. [Deployment choices and evidence](../report/dec03/operator-decision.md)

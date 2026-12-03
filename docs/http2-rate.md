# Increasing unary gRPC load across 21 HTTP/2 connections

The cluster comparison that motivated this test recorded 21 active TCP connections across two service ports on one receiver. At 14,000 unary RPC/s, the reported inbound and outbound p99s were 12.6 and 24.9 ms. At 29,700 RPC/s they were 75.8 and 153.9 ms. Receiver proxy CPU went from 4.23 to 8.11 cores. A separate sample at 32,500 RPC/s reached 8.67 cores. Micro-batching at similar item throughput reduced the RPC rate to about 570/s, proxy CPU to 0.87 cores and the two p99s to 2.3 and 5.0 ms.

Those observations associate the tail with unary RPC load. They leave two questions open. Did an individual receiver worker run out of CPU capacity? How much of a slow outbound request elapsed before the receiver first recorded that request? The benchmark measures both worker utilization and paired request timings.

## Results on eight distinct physical cores

At 30,000 offered RPC/s the Ryzen sustained the target with zero caller errors in all six trials. Default placement gave the busiest receiver worker five connections in each trial. It used 42.6–47.1% of one logical CPU and run p99 remained below 5.1 ms. At 75,000 RPC/s, one worker with eight connections used **98.85%** of one CPU. Client p99 reached **88.5 ms** over the run and **101.6 ms** in its worst one-second interval. Goodput fell to **61,924 RPC/s** with 12,019 caller errors. The worker's dispatcher loop p99 was 19.5 ms, and it spent 0.49% of its time waiting on the Linux runqueue.

Each row gives medians of three 15-second trials. The range is the smallest and largest run p99 in that group. The CPU percentages are the busiest worker’s average over a run.

| Offered RPC/s | B placement | Successful RPC/s | Client p99 (ms) | Run p99 range (ms) | Hottest B worker | Hottest A worker |
| ---: | --- | ---: | ---: | ---: | ---: | ---: |
| 14,000 | Exact | 13,999 | 2.3 | 2.2–3.4 | 19.7% | 21.0% |
| 30,000 | Exact | 30,000 | 4.4 | 3.1–8.6 | 31.1% | 32.7% |
| 30,000 | Default | 30,000 | 4.9 | 3.7–5.1 | 45.6% | 34.4% |
| 60,000 | Exact | 59,650 | 47.6 | 11.2–65.7 | 55.3% | 62.3% |
| 60,000 | Default | 58,230 | 74.0 | 31.3–81.7 | 83.9% | 64.1% |
| 75,000 | Exact | 68,424 | 86.6 | 43.9–88.1 | 69.9% | 81.3% |
| 75,000 | Default | 70,488 | 71.0 | 30.0–88.5 | 94.0% | 71.4% |

At 75,000 RPC/s under default placement, the busiest worker owned **3, 5 and 8 connections** in successive trials. Its CPU use was **59%, 94% and 99%** and the corresponding p99s were **30.0, 71.0 and 88.5 ms**. Under exact placement no worker owned more than three connections, yet p99 still reached 88.1 ms in one trial. The outbound worker was busier than the inbound worker in that trial, and the run recorded errors and an admission backlog. A high end-to-end p99 by itself cannot identify which proxy is saturated. [Per-run concurrency, timing, errors and throughput](http2-rate-measurements.csv)

## SMT affinity control

Six additional runs kept B at eight Envoy workers and 21 evenly placed HTTP/2 connections. At a fixed 75,000 offered RPC/s, we alternated which eight logical CPUs B could use.

| Physical cores available to B | Run p99s in block order (ms) | Median successful RPC/s | Caller errors across three runs |
| --- | --- | ---: | ---: |
| Eight distinct cores, one hardware thread each | 62.5, 57.3, 75.6 | 72,886 | 78,173 |
| Four cores, both hardware threads on each | 56.3, 71.4, 106.9 | 69,890 | 212,826 |

The paired-core mask raised median p99 from 62.5 to 71.4 ms. The effect changed direction in the first block. The slowest paired-core trial delivered 54,980 successful RPC/s with 143,732 caller errors. Across all 27 completed trials the largest run p99 was **106.9 ms**, the largest one-second p99 was **139.0 ms**, and all three proxies recorded zero throttled periods. Normal background work and variable host pressure limit the precision of these three-repeat comparisons. We did not measure clock speed or cache misses.

## What a twofold reporter ratio looks like on the same RPCs

In the first 75,000 RPC/s exact-placement trial, sampled A p99 was **59.6 ms** and sampled B p99 was **29.2 ms** across 62,721 matched successful first attempts. For the slowest 1% as ranked at A, the **mean A duration was 69.4 ms**. Of that, 20.1 ms elapsed before B's recorded start, 29.3 ms inside B's recorded stream lifetime and 20.0 ms after B's recorded end. This directly demonstrates that a near-twofold p99 ratio is compatible with substantial time on both sides of B’s timing interval. The cluster’s proposed 78 ms receive-side queue requires its own paired observations.

## Workload

Two outbound Envoys sent traffic through one inbound Envoy using the full L7 profile and mTLS. Both senders used four workers. B used eight workers throughout. The load generator opened eleven channels through one sender and ten through the other, with equal offered traffic per channel. A separate upstream pool per channel preserved that count at B. Every timed run cross-checked B’s HTTP/2 gauge, all eight worker connection gauges, total accepted HTTP/2 connections and successful TLS handshakes. [Envoy threading model](https://www.envoyproxy.io/docs/envoy/latest/intro/arch_overview/intro/threading_model)

The rate sweep used a Ryzen 9 9950X, Linux 7.0 and the Istio 1.32.1 Envoy binary on loopback. In each 15-second measurement, B's workers could run on eight distinct physical cores. Callers, generator and backend had disjoint CPU sets from B. B used default listener placement in one arm. In the other, exact balancing gave five workers three connections each and three workers two each. Both caller listeners used exact balancing. Fresh connections and proxies were created for each trial. Repetitions alternated trial order.

The request had a 2 KiB value, with up to 128 in-flight RPCs per channel and five seconds of warmup. The mock handler returned immediately to avoid the 1.2 ms artificial delay of the earlier connection experiment. All three proxies had cgroup CPU weight 4 and unlimited CPU quota. Normal host activity continued. We did not change frequency settings or add a synthetic neighbour. The cluster had eight caller pods, a different processor and application, and two service ports. The local setup tests a specific queueing mechanism with one service port.

## What the cluster numbers establish

The peak-hour calculation `8.11 / 21 = 0.386` apportions process-wide CPU equally across 21 sockets. The actual distribution depends on per-connection traffic, worker placement and work elsewhere in the process. At most 21 workers can own those 21 simultaneous Envoy-accepted connections. The container’s OS thread count includes threads doing other work. A connection count measured at the service port also needs to be checked against the inbound Envoy listener to establish which sockets it counts. Per-worker on-CPU time and dispatcher durations during the spike would directly test saturation. A lower aggregate CPU reading on a caller cannot exclude a hot worker on that caller.

The 29,700 RPC/s sample used roughly 273 µs of receiver **process CPU** per reported RPC, assuming the two metrics cover the same traffic and interval. At 14,000 RPC/s the corresponding figure is 302 µs. Near-constant CPU cost per call can coexist with sharply rising latency as queues build. These figures cannot determine single-thread Ryzen versus EPYC performance, nor the effect of SMT, CPU boost or cache pressure from a concurrent build.

An outbound request-duration histogram and an inbound histogram each rank their own observations. Their p99s can describe different RPCs, particularly if one reporter covers one caller class and the other covers all callers on both ports. A roughly twofold ratio persisted in the micro-batched figures too. Assigning the difference to a TCP receive buffer or an HTTP/2 flow-control stall requires additional measurements. Likewise, node-correlated L4 tails and a cgroup PSI percentage cannot quantify the scheduler delay of a particular L4 request. [Istio standard metrics](https://istio.io/latest/docs/reference/config/metrics/) · [Linux pressure stall information](https://docs.kernel.org/accounting/psi.html)

## Reading the measurements

The load generator records successful RPC latency from call invocation and scheduled latency from the intended arrival time. Goodput counts successful calls started in the measurement window per second. Compare goodput, errors, planned arrivals and scheduled completions when a run cannot keep up. A run p99 covers 15 seconds. The one-second peak is the worst interval inside a run. Per-worker CPU is a percentage of one logical CPU. Per-proxy CPU is in cores. [Per-run data](http2-rate-measurements.csv)

We also sampled both Envoys’ access logs on the same request-ID suffix, approximately 1 in 16 requests. On the same host clock, we joined unique, successful, single-attempt RPCs whose outbound start fell in the timed window. For each pair we measured the time from A’s start to B’s start, B’s own recorded duration, and the time from B’s end to A’s end. The CSV includes the means of those three segments for the slowest 1% **ranked by A duration**. This includes proxy processing, transport and scheduling between stream timestamps. The timestamps alone cannot identify time in a particular kernel or HTTP/2 queue. [Envoy stream timing definitions](https://www.envoyproxy.io/docs/envoy/latest/configuration/advanced/substitution_formatter.html)

We matched 1,319,037 of 1,319,043 eligible outbound records. Three malformed lines in a shared caller timing log were excluded before pairing. The runner now writes the two caller logs separately. One interrupted SMT trial was repeated and only its completed replacement is included. These timing logs are independent of the load generator's latency and goodput measurements.

## Reproduce

```bash
make build configs
export ENVOY_BIN="$PWD/bin/envoy-istio-1.32.1-linux-amd64"
python3 scripts/run-connection-sweep.py --rate-sweep
python3 scripts/run-connection-sweep.py --smt-pair-cpus 0-3,16-19
```

The last command holds the offered rate at 75,000 RPC/s and alternates exact-placement trials on CPUs 0–7 with trials on four complete SMT pairs. Both masks contain eight logical CPUs. Check the physical topology before using these masks on another machine. Each invocation writes a manifest, per-run CSV, Envoy configurations, paired timing inputs and one-second scheduler and dispatcher traces under the printed results directory.

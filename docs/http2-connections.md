# HTTP/2 connection concentration at 25,000 gRPC calls/s

Two caller proxies sent unary RPCs over mTLS to one inbound proxy. Earlier cluster measurements showed 100–187 ms p99 with little container CPU pressure. A busy Envoy worker can queue work in userspace while other workers are idle. Each accepted TCP connection, including its HTTP/2 streams, stays on one worker. We tested whether a few connections per backend could account for that tail. [Cluster context](cpu-weight.md#comparison-with-the-cluster) · [Envoy threading model](https://www.envoyproxy.io/docs/envoy/latest/intro/arch_overview/intro/threading_model)

## Two connections landing on one inbound worker

The same two mTLS connections carried 25,000 offered RPC/s into an eight-worker Envoy. Under default placement, sometimes both connections landed on the same worker. That assignment alone was enough to saturate a worker and produce a **174.2 ms one-second RPC p99** on loopback. Each row below gives the median of three 15-second trials with identical proxy configurations. The worst interval is the maximum across each group. [All 24 trials](http2-connection-measurements.csv)

| Observed placement | Run RPC p99 | Worst one-second RPC p99 | Successful RPC/s | Hottest worker CPU | B CPU pressure | Hottest worker loop p99 | Handler p99 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| One connection on each of two workers | 28.4 ms | 49.2 ms | 25,000 | 51.8% | 0.231% | 0.65 ms | 2.98 ms |
| Both connections on one worker | 111.8 ms | 174.2 ms | 17,191 | 97.6% | 0.044% | 20.50 ms | 3.59 ms |

For the one-worker placements, the three run-level p99s were **104.1, 111.8 and 117.6 ms**. In 36 of their 45 one-second intervals, p99 reached at least 100 ms. That worker spent a median 0.091% of its time waiting on the Linux runqueue. The long dispatcher iterations and modest change in handler time are consistent with work backing up at the inbound worker. The three split placements and all 18 pool-sweep runs stayed below 100 ms in every one-second interval. All 24 trials recorded zero throttled periods across the proxies.

The large tails came with overload. Every one-worker run fell below the target, yielding 16,923–19,647 successful RPC/s. The three runs counted 169,510 caller errors in total. B also recorded upstream active-request overflows in every run, including warmup. Median scheduled p99 was 3.22 s once waiting for a load-generator slot was included. The split placements sustained the target with zero errors and zero upstream active-request overflows.

The local overloaded proxy used about one CPU in total. The cluster reported 3–5 CPUs and used a different host and network. To check for this mechanism there, align worker CPU with per-worker active connections and dispatcher loop duration during the same p99 spike, and check successful throughput and upstream overflows. The cluster’s scrape and histogram windows also matter when comparing its 170 ms with the local one-second observation.

## Connection-pool sweep

The follow-up load sweep held the receiver at 21 persistent HTTP/2 connections and measured the busiest worker as the offered rate rose. [14,000–75,000 RPC/s with 21 connections](http2-rate.md)

With four workers per caller, increasing the verified inbound count from 8 to 40 moved median RPC p99 from 5.24 to 5.26 ms under default placement. Exact placement gave all eight inbound workers a connection and changed median p99 by less than half a millisecond at either pool size. Every run delivered approximately 25,000 successful RPC/s with zero caller errors.

| Workers per caller | A pool | B placement | H2 connections at B | B workers with connections | RPC p99 (ms) | Hottest B worker CPU | Handler p99 (ms) |
| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: |
| 4 | Shared | Default | 8 | 5–6 | 5.24 | 36.8% | 3.15 |
| 4 | Per channel | Default | 40 | 8 | 5.26 | 31.4% | 3.12 |
| 4 | Shared | Exact | 8 | 8 | 4.81 | 25.4% | 3.15 |
| 4 | Per channel | Exact | 40 | 8 | 5.30 | 24.0% | 3.21 |
| 1 | Shared | Exact | 2 | 2 | 7.10 | 51.0% | 3.09 |
| 1 | Per channel | Exact | 40 | 8 | 16.26 | 22.4% | 2.78 |

Latencies and CPU percentages are medians of three runs. The one-worker callers showed more variation. Individual RPC p99s ranged from 6.25 to 25.04 ms with two inbound connections and from 6.30 to 20.40 ms with forty. Spreading the forty connections across B reduced its busiest worker’s CPU use, while the busiest outbound worker rose from 55.5% to 63.2%.

## Workload and controls

The test used the Istio 1.32.1 Envoy binary on a Linux 7.0 Ryzen 9 9950X. Both outbound proxies and the inbound proxy used the repository’s full L7 profile. Each proxy had an uncapped cgroup with weight 4. B had eight workers on eight distinct physical cores. The callers, load generator, and backend used separate CPU sets from B. There was no synthetic competitor. The backend ran on loopback and the load generator paced arrivals evenly.

All runs used **40 caller channels**, 20 per caller, with up to 32 in-flight requests per channel, a 2 KiB request value, and a 1.2 ms handler timer. We held offered load at 25,000 RPC/s across both callers. Each new proxy set warmed up for five seconds before a 15-second measurement.

| Setting | What changes |
| --- | --- |
| Shared or per-channel upstream pools on A | The default shares an upstream pool for traffic to B on an outbound worker. Setting `connection_pool_per_downstream_connection` on the service cluster gives each caller channel its own pool. We counted the resulting connections at B. |
| Default or exact placement on B | The default allows uneven placement. `connection_balance_config.exact_balance` distributes newly accepted connections across workers by connection count. Streams on an established connection keep the same worker. |
| Four or one worker per outbound proxy | Four is the baseline. One worker per caller lets us test a pair of shared connections into B. Comparisons within each worker count hold outbound concurrency fixed. |

The main sweep interleaved six configurations in three blocks. A second experiment kept the configuration identical across trials with one worker per caller, shared pools and default placement on B. During warmup it classified the two connections by their observed worker assignments. Across 17 draws, three landed both connections on one worker and fourteen split them. The runner retained the first three trials from each group. Selection used placement alone, before the timed window.

## Measurements

The collector polled B’s admin endpoint once a second during load. It cross-checked the HCM’s active HTTP/2 gauge with all eight listener worker gauges and recorded completed TLS handshakes. The CSV gives the per-worker connection counts in worker-index order at the middle sample. Each RPC p99 pools successful calls from both callers. Scheduled p99 includes waiting for a caller slot. The CSV also records errors, successful RPC/s and scheduled completions. [Per-run measurements](http2-connection-measurements.csv)

For the busiest inbound worker by measured CPU time, we report its mean CPU use as a fraction of one logical CPU, its runnable wait from Linux `schedstat`, and the median of its sampled one-second dispatcher loop p99s. Dispatcher time measures an event-loop iteration and can cover many requests. The mock backend timed one in 64 handler invocations. Its p99 covers the handler body, including the timer and wake-up, for samples starting inside the measured window. Queueing before the handler starts is outside that measurement. [Envoy dispatcher metrics](https://www.envoyproxy.io/docs/envoy/latest/operations/performance)

## Reproduce

The defaults assume the CPU and SMT layout of this machine. On another host, set `SERVER_ENVOY_CPUS`, `CLIENT_ENVOY_CPUS`, `CLIENT2_ENVOY_CPUS`, `LOADGEN_CPUS` and `MOCK_CPUS` to appropriate disjoint physical cores. The runner uses a user systemd manager with the cgroup v2 CPU controller.

```bash
make build configs
export ENVOY_BIN="$PWD/bin/envoy-istio-1.32.1-linux-amd64"
python3 scripts/run-connection-sweep.py
python3 scripts/run-connection-sweep.py --two-connection-placement
```

Each invocation prints its results directory and saves the configurations, Envoy version, scheduler traces, per-worker connection and dispatcher samples, handler samples and per-trial CSV. In the placement experiment, each draw also retains its warmup assignment.

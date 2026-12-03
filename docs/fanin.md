# Two gRPC callers, one backend

Each simulated A replica has its own Envoy process, HTTP/2 connection pool and
CPU budget. Both outbound proxies send traffic to the same inbound Envoy at B
over mutually authenticated TLS. B forwards each unary RPC to a single mock
service. The caller observes both the request and response paths in one timer.
Each session comprises 64 timed comparisons and controls, including overload outcomes.
[Original per-run measurements](fanin-measurements.csv) · [Repeat measurements](fanin-repeat-measurements.csv)

## Repeat with measured background CPU

The repeat used the same workload, CPU pinning, proxy quotas and number of
runs per case. Across the 64 accepted runs, estimated background CPU had a
median of **0.16 logical cores out of 32** and a maximum run average of 1.10
cores. The original session has ten-minute whole-host samples, which include
the benchmark. Its background CPU during individual runs is unknown.

The runner checked the host for two seconds before each trial and sampled
ten seconds after warmup. It accepted the first trial per case with at most
1.5 background cores across the host and 0.75 on B’s CPU set, plus a
one-second host peak of at most 3 cores during measurement. Selection used
CPU activity alone. It took 79 attempts to obtain 64 qualifying runs.
Background CPU is estimated by subtracting the six benchmark processes’
CPU ticks from host busy ticks. Accounting differences can produce small
negative residuals, which the CSV preserves. [Repeat measurements](fanin-repeat-measurements.csv)

| Even arrivals, 8,500 aggregate RPC/s, 500m per proxy | First session p99 (ms) | Quiet repeat p99 (ms) | Repeat goodput (RPC/s) | Repeat errors across runs |
|---|---:|---:|---:|---:|
| L4 → L4 | 3.15 | 2.50 | 8,500 | 0 |
| L7 → L4 | 10.83 | 2.85 | 8,500 | 0 |
| L4 → L7 | 299.77 | 196.48 | 8,499 | 0 |
| L7 → L7 | 494.59 | 100.93 | 8,500 | 0 |

Each entry in the table is the median of three runs, except the summed errors. Across all five full-L7 observations at 500m, including the independent B-quota controls, quiet p99 ranged from 64.06 to 160.64 ms with a median of 100.93 ms. In the highest-p99 run, latency from scheduled arrival was 170.24 ms, successful throughput was 8,501 RPC/s and the caller recorded zero errors. With one core at B and 500m on each caller, full-L7 p99 was 3.32–3.39 ms. B was throttled in 0% of sampled periods across the two runs.

| Full L7, additional scenarios | First session p99 (ms) | Quiet repeat p99 (ms) | Repeat goodput (RPC/s) | Repeat errors across runs |
|---|---:|---:|---:|---:|
| 8,500 steady, uncapped | 4.225 | 3.44 | 8,500 | 0 |
| 17,000 steady, uncapped | 10.11 | 4.37 | 17,000 | 0 |
| 17,000 steady, 500m per proxy | 305.15 | 300.67 | 9,074 | 533 |
| 8,500 average in bursts, 600m at A / 1 core at B | 140.67 | 80.45 | 8,500 | 0 |
| 17,000 average in bursts, 1.2 cores at A / 2 cores at B | 77.50 | 51.45 | 17,000 | 0 |

All 64 repeats used the same burst-capable load generator. The first session’s 16 uncapped baseline runs preceded the burst option. The other 48 matched the repeat’s executable and base-configuration hashes.

## Original evenly paced comparison

The four columns below give end-to-end RPC p99 in milliseconds. Each L4 or
L7 choice on A applies to both outbound replicas. Each value is the median
of the run-level p99s. There were two runs per path with uncapped proxies
and three per path in the 500 millicore comparison at 8,500 RPC/s.

| Aggregate offered RPC/s | CPU limit per proxy | L4 → L4 | L7 → L4 | L4 → L7 | L7 → L7 |
|---:|---|---:|---:|---:|---:|
| 8,500 | Uncapped | 2.94 | 3.50 | 3.56 | 4.23 |
| 17,000 | Uncapped | 3.66 | 13.91 | 4.22 | 10.11 |
| 8,500 | 500m | 3.15 | 10.83 | 299.77 | 494.59 |

At 8,500 offered RPC/s with a 500m limit on each proxy, the first block
measured **3.60 ms on L4 and 179.58 ms on full L7**. Full L7 sustained
8,499 successful RPC/s with zero failures and zero upstream retries. The
outbound proxies were unthrottled during the CPU sample. B consumed 0.497
cores and was throttled in every sampled 100 ms period. P99 measured from
scheduled arrival was 194.94 ms. The two callers' RPC p99s were 149.63
and 193.79 ms respectively.

The next two full-L7 runs returned 494.59 and 499.20 ms RPC p99, delivered
7,118 and 7,257 successful RPC/s, and recorded 264 and 77 errors. In both,
scheduled p99 approached six seconds as work accumulated at the caller.
L4 sustained the target in all three blocks, with p99 between 2.74 and
3.60 ms. Enabling L7 only at B also drove p99 above 295 ms in all three
blocks. B was throttled in every sampled period on both inbound-L7 paths.
Across the otherwise identical mixed paths, B saw 40 TLS handshakes with
outbound L4 and eight with outbound L7. Changing A can therefore change the
connection distribution B sees as well as the work performed at A.

In two further pairs, both A proxies stayed at 500m and only B's quota
changed. With 500m at B, full-L7 p99 was 9.53 ms and 195.97 ms. B was
throttled in 36% and 100% of sampled periods, respectively. With one core
at B, p99 was 3.75 ms and 3.23 ms with zero sampled throttle events.
All four runs sustained 8,500 RPC/s without errors. Across all five
full-L7 observations at 500m, p99 ranged from 9.53 to 499.20 ms with a
median of 195.97 ms.

At 8,500 RPC/s **per caller** with the same 500m limits, full L7 reached
304.13 and 306.18 ms p99. It delivered only 9,531 and 9,051 successful
RPC/s of the 17,000 offered and recorded 777 and 228 errors. L4 sustained
the load in both runs with zero errors and p99 of 2.67–2.69 ms.

The 170 ms observation falls within the tails produced on this host.
The local results identify a possible mechanism to test against production
CPU throttling and successful throughput. Adding the p99s of individual
hops would assume their slow requests line up, and the mixed-path
measurements show that changing one hop can change the load on the other.
The reported production fan-in and rate informed the benchmark. Connection
counts, proxy limits, worker counts, handler time and burst shape were
experimental choices.

## Synchronized callers

The next comparison used a 40% duty cycle with a one-second period. Both
callers sent at 2.5 times their average rate during the active interval.
There were 24 in-flight slots per connection. Every path delivered its
target rate in every repetition with zero errors and zero upstream retries.

| Average RPC/s | Each A / B CPU limit | L4 → L4 p99 | L7 → L4 p99 | L4 → L7 p99 | L7 → L7 p99 | L7 → L7 scheduled p99 |
|---:|---|---:|---:|---:|---:|---:|
| 8,500 | 600m / 1 core | 3.19 ms | 81.66 ms | 158.46 ms | 140.67 ms | 334.59 ms |
| 17,000 | 1.2 / 2 cores | 4.25 ms | 69.79 ms | 83.49 ms | 77.50 ms | 348.03 ms |

At 8,500 RPC/s the full-L7 RPC p99 ranged from 100.29 to 144.51 ms across
three runs. Scheduled p99 includes work that waited at A for an in-flight
slot. The higher-rate row has twice the CPU budget at each proxy, so it is
a separate operating point.

Two controls kept 8,500 average RPC/s and the same in-flight limit. Spreading
the requests evenly with the 600m/1-core budgets gave a full-L7 p99 of 3.15
and 19.44 ms. Keeping the synchronized bursts and lifting the CPU limits
gave 4.29 and 4.45 ms. The long tail appeared when bursts and quotas acted
together in this comparison.

## Reproduce the comparison

These runs used the Linux amd64 Envoy from Istio 1.32.1 on a Ryzen 9 9950X.
The three proxies, the caller and the backend ran on loopback. A single load
generator scheduled arrivals for both callers against a common clock. Each
caller had 20 long-lived connections. The value in each request was 2 KiB.
The backend waited on the same 1.2 ms async timer in every path to model a
short service call. Timer resolution and scheduling also contribute to the
observed L4 baseline. Each timed run started fresh proxies, warmed them for
3 seconds and measured for 12 seconds.

The L4 profile forwards TCP and logs connections. The full L7 profile
terminates HTTP/2 and runs the repo's peer metadata, stats, Lua and per-RPC
access logs. Both preserve mTLS on the inter-proxy hop. In the mixed path
with outbound TCP and inbound HTTP/2, the TCP proxy advertises `h2` during
the TLS handshake so the inbound HTTP connection manager selects HTTP/2.

On a fresh checkout, extract Envoy from the 1.32.1 image and build the
benchmark. If you already have several proxy versions, set `ENVOY_BIN` to
your 1.32.1 executable.
These CPU masks assume the 32 logical CPUs and sibling layout of the test host.

```bash
make build
./scripts/extract-envoy.sh docker.io/istio/proxyv2:1.32.1
export ENVOY_BIN="$PWD/bin/envoy-linux-amd64"
export CLIENT_ENVOY_CPUS=8-9,24-25 CLIENT2_ENVOY_CPUS=10-11,26-27
export SERVER_ENVOY_CPUS=0-7,16-23 LOADGEN_CPUS=12-13,28-29 MOCK_CPUS=14-15,30-31
export CLIENT_CONCURRENCY=4 SERVER_CONCURRENCY=8 WARMUP_SECS=3 DURATION_SECS=12
TARGET_RPS=8500  ./scripts/run-fanin.py --repeats 2
TARGET_RPS=17000 ./scripts/run-fanin.py --repeats 2
TARGET_RPS=8500 CLIENT_CPU_QUOTA=50% SERVER_CPU_QUOTA=50% ./scripts/run-fanin.py --repeats 3
```

To vary only B's budget while keeping both A proxies at 500m, run the full
L7 path with the same application delay, rate and connection limits.

```bash
for inbound in 50% 100%; do
  CALLERS=2 CONNECTIONS=20 MAX_IN_FLIGHT=32 APP_DELAY_US=1200 TARGET_RPS=8500 \
    CLIENT_CPU_QUOTA=50% SERVER_CPU_QUOTA="$inbound" ./scripts/run-profile.sh 05-l7-prod-full
done
```

The synchronized burst experiment schedules each second's requests during
its first 400 ms. For 8,500 RPC/s total, that gives 21,250 RPC/s during the
active interval. The other 600 ms allow queues to drain. At 17,000 RPC/s
total, the corresponding peak is 42,500 RPC/s. All four paths in each
comparison use the same arrival schedule, connection count and CPU budgets.

```bash
export MAX_IN_FLIGHT=24 BURST_PERIOD_MS=1000 BURST_DUTY_PERCENT=40
TARGET_RPS=8500 CLIENT_CPU_QUOTA=60% SERVER_CPU_QUOTA=100% ./scripts/run-fanin.py --repeats 3
TARGET_RPS=17000 CLIENT_CPU_QUOTA=120% SERVER_CPU_QUOTA=200% ./scripts/run-fanin.py --repeats 2
```

## Reading the measurements

RPC p99 starts when the load generator invokes the gRPC method and ends when
the successful response returns. Scheduled p99 starts at the intended arrival
time, before waiting for a connection's in-flight permit. Both histograms
merge individual observations across callers. Retries stay inside the RPC
timer. Failed calls and scheduled requests that were never issued are counted
separately. Successful calls that started before the measurement window ended
are allowed to finish.

Each run writes `result.json`, both callers' p99s, the three Envoy admin
stat snapshots, and CPU limit and throttling snapshots when quotas are in
use. The matrix writes `manifest.json`, `measurements.csv` and `summary.md`.
The initial uncapped matrices used the two-caller load generator before
the optional burst switch was added. All four paths within each matrix
used the same executable. The later steady and burst controls used the
same burst-capable build.
The throttle percentage measures the fraction of cgroup enforcement periods
in which the proxy was throttled. A group that exhausts its CPU budget can
wait for the next quota refill. [Linux CPU bandwidth control](https://www.kernel.org/doc/html/latest/scheduler/sched-bwc.html)

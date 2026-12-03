# How an uncapped inbound Envoy behaves under CPU contention

Kubernetes maps a CPU request into a relative share of CPU time. On Linux cgroup v2, runnable sibling groups compete according to their `cpu.weight` on shared CPUs. An uncapped container can borrow idle capacity. A busy application in the same pod can compete directly with its sidecar. For competing pods, the relative weights at their common ancestor also matter. EEVDF uses virtual lag and deadlines to schedule eligible work. Weighted CPU sharing also predates EEVDF. [Kubernetes resource management](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/) · [Linux cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html#weights) · [Linux EEVDF scheduler](https://docs.kernel.org/scheduler/sched-eevdf.html)

A CPU request of `100m` produces 102 CPU shares in kubelet. The table gives the weights calculated from two upstream implementations. The older formula uses integer division. Upstream runc adopted the newer formula in v1.3.2. Read `cpu.weight` at the container’s cgroup path to establish the value applied by the installed runtime. The local tests set weights directly and verified them through this file. [Kubelet share calculation](https://github.com/kubernetes/kubernetes/blob/v1.32.1/pkg/kubelet/cm/helpers_linux.go) · [runc v1.2.0 conversion](https://github.com/opencontainers/runc/blob/v1.2.0/libcontainer/cgroups/utils.go) · [Open Containers conversion](https://github.com/opencontainers/cgroups/blob/v0.0.5/utils.go#L417-L441) · [Kubernetes conversion and adoption notes](https://kubernetes.io/blog/2026/01/30/new-cgroup-v1-to-v2-cpu-conversion-formula/)

| CPU request | CPU shares | Older weight | Newer weight |
| ---: | ---: | ---: | ---: |
| 100m | 102 | 4 | 17 |
| 4 CPUs | 4,096 | 157 | 303 |
| 16 CPUs | 16,384 | 625 | 942 |

## Results

At 8,500 offered RPC/s, local L7 p99 reached 170–174 ms when a synthetic neighbour competed with the inbound proxy B for 200 ms every second. Each row shows the median of three runs. Errors are totals across all three runs. L4 and L7 both used mTLS. [All 27 measurements](cpu-weight-measurements.csv)

| Path | B CPU weight | RPC p99 (ms) | Successful RPC/s | B CPU (cores) | Errors |
| --- | ---: | ---: | ---: | ---: | ---: |
| L7 | 4 | 173.06 | 8,468 | 0.538 | 1,089 |
| L7 | 100 | 5.11 | 8,500 | 0.584 | 0 |
| L4 | 4 | 13.83 | 8,500 | 0.208 | 0 |

All three L7 weight-4 runs landed between **170.62 and 173.95 ms**. One reached 170.62 ms at 8,499.58 successful RPC/s with zero caller errors. The other two reported 397 and 692 errors. Increasing only B’s configured weight cut median L7 p99 by a factor of 34. In the same runs the median peak one-second CPU pressure in B’s cgroup (`cpu.pressure some`) fell from 28.3% to 7.1%. All 27 trials recorded zero throttled periods on the three proxies and zero per-CPU steal.

With the controlled neighbour off, the weight-4 L7 proxy sustained the offered load. With the neighbour continuously runnable, the same proxy fell into overload.

| B CPU weight | L7 p99, neighbour off (ms) | L7 p99, continuous neighbour (ms) | Successful RPC/s, continuous | B CPU (cores), continuous |
| ---: | ---: | ---: | ---: | ---: |
| 4 | 6.62 | 1,389.57 | 2,546 | 0.158 |
| 17 | 5.26 | 246.78 | 8,500 | 0.541 |
| 100 | 5.16 | 5.80 | 8,500 | 0.611 |

With four saturated CPUs and two runnable sibling groups of weights 4 and 100, B’s expected share is roughly `4 × 4 / (4 + 100) = 0.154` cores. We measured 0.158. At that weight, median scheduled p99 reached 10.28 seconds as calls queued at the generator. At weight 17 the median goodput hides one run that delivered only 8,187 successful RPC/s.

## Comparison with the cluster

The cluster ran Linux `6.8.0-139-generic`, with an L4 p99 near 3 ms and observed proxy usage reaching 3–5 CPUs. Both callers’ outbound proxies and the backend’s inbound proxy had the same 100m CPU request. Each caller app requested four CPUs and the backend app requested sixteen. All else equal, the inbound proxy therefore has a smaller relative share when it and its own app are runnable on the same saturated CPUs. A 16-CPU request alone tells us nothing about how much CPU the app was using at the time. The benchmark varied only the inbound weight, kept both outbound weights at 100, and chose a separate weight-100 group as the competitor.

The cluster reported a 100–187 ms pre-batch RPC p99 at about 25,000 unary RPC/s into one backend. The inbound proxy's cgroup CPU pressure peaked at **0.069%** over the reported lookback, and the largest reported outbound proxy peak was **0.180%**. Host CPU pressure was **3–7%**. In the local 8,500 RPC/s runs that reached 170–174 ms, inbound CPU pressure averaged **20.1–24.6%** over each 12-second measurement and peaked at **23.1–30.3%** in one-second intervals. The local competitor produced a measurable scheduling delay. The cluster measurements argue against sustained CPU-weight starvation as the primary cause of its pre-batch tail.

cAdvisor's `container_pressure_cpu_waiting_seconds_total` exports the container's `cpu.pressure some total` in seconds. Keep one series per proxy and compare `100 * rate(container_pressure_cpu_waiting_seconds_total{container="istio-proxy"}[$__rate_interval])` with RPC p99 over the same pods and time windows in Grafana. Use percent units on a 0–100 scale and record the scrape interval and rate window. The five-hour lookback specifies when the reported peak was sought. The underlying rate window determines how much a short stall is smoothed. PSI aggregates pressure across CPUs, so a worker's individual runqueue delay can also be obscured. [cAdvisor exporter](https://github.com/google/cadvisor/blob/v0.52.1/metrics/prometheus.go) · [Linux 6.8 PSI accounting](https://github.com/torvalds/linux/blob/v6.8/kernel/sched/psi.c#L59-L104)

At the pre-batch load, one candidate is a busy Envoy worker handling many streams on a few long-lived HTTP/2 connections. Each accepted connection stays on one worker. A request can queue behind other streams while that worker is already running. Compare B's per-worker CPU time, runqueue wait and dispatcher loop duration with its accepted connection count, RPC p99 and backend handler duration. A connection-count sweep at fixed load and worker count can test this explanation if the number of connections actually reaching B changes. [Envoy threading model](https://www.envoyproxy.io/docs/envoy/latest/intro/arch_overview/intro/threading_model) · [Envoy dispatcher statistics](https://www.envoyproxy.io/docs/envoy/latest/operations/performance)

The reported post-batch p99 of 5.5–6.3 ms is a separate operating point. Istio publishes request-duration distributions from both proxies. The source and destination p99s can represent different RPCs, so their difference cannot establish a cross-rack RTT. To attribute the gap, compare timings for the same slow RPC across the caller, both proxies and the backend. A transport RTT measurement between those endpoints tests the network explanation independently. [Istio standard metrics](https://istio.io/latest/docs/reference/config/metrics/)

## Setup

Two callers offered a combined 8,500 evenly spaced unary gRPC calls/s over mTLS, with 20 connections per caller, a 2 KiB request value, and a 1.2 ms backend timer. Each outbound Envoy had four workers and weight 100. B had eight workers pinned to four logical CPUs on distinct physical cores. Every proxy used the Istio 1.32.1 Envoy binary. The Ryzen 9 9950X host ran Linux 7.0.0-44-generic with fair group scheduling enabled and sched_ext disabled. Tests used loopback and fresh proxies with three seconds of warmup and twelve seconds of measurement.

The controlled competitor was a single sibling cgroup of weight 100 with one process pinned to each of B’s four CPUs. In the continuous test, all four stayed runnable. In the pulsed test, they woke together for 200 ms of each second and slept for the other 800 ms. RPC arrivals remained evenly paced throughout. The benchmark placed the two A proxies, load generator, and mock services on separate physical cores from B. The competitor exited between trials. The runner checked B and the competitor had the same cgroup parent, verified the weights through the kernel, and checked B and its ancestors for finite quotas. Ordinary host activity continued in trials with the controlled competitor off. The per-run CSV includes an estimate of other busy CPU time on B’s CPU set.

The runner sampled B and competitor CPU usage across an interior eleven-second window. RPC p99 measures successful calls from invocation to response. Scheduled p99 also includes waiting at the caller for an in-flight slot. Under overload, some planned arrivals never issued. The CSV records planned arrivals, scheduled successes, scheduled errors, and achieved RPC/s so a low error count can be interpreted alongside the backlog.

## Reproduce

The defaults assume the CPU and SMT layout of this host. Adjust `WEIGHT_TEST_CPUS`, `CLIENT_ENVOY_CPUS`, `CLIENT2_ENVOY_CPUS`, `LOADGEN_CPUS`, and `MOCK_CPUS` for a different machine. Keep B's CPU set separate from the other benchmark processes. The runner uses a user systemd manager with the cgroup v2 CPU controller and stops the synthetic competitor after each trial.

```bash
make build configs
export ENVOY_BIN="$PWD/bin/envoy-istio-1.32.1-linux-amd64"
python3 scripts/run-cpu-weight.py --repeats 3
python3 scripts/run-cpu-weight.py --compare-protocols-at 4 --neighbor-on-ms 200 --repeats 3
```

Each invocation prints its results directory. The manifest records the trial order and workload settings. Each trial retains the per-second scheduler trace and load generator output.

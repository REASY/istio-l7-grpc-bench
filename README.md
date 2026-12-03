# Istio L7 vs L4 gRPC Hot-Path Benchmark

This benchmark measures the CPU and latency of proxying gRPC through two Istio
1.29.5 Envoys on one Linux host. It uses mTLS between the proxies and can run
without Kubernetes.

## Benchmark configuration

The workload sends unary `StoreRecordWithTtl` calls. The profiles add HTTP/2
routing, Istio peer metadata and statistics, Lua header mutations, gRPC access
logging, and a text access log to stdout. The Envoy binary comes from
`docker.io/istio/proxyv2:1.29.5`. The client and server use ECDSA P-256 certificates.
The extraction script supports Linux amd64 and arm64 and accepts an
`ENVOY_IMAGE` override. The HTTP profiles allow up to 200 headers and 96 KiB
of request headers and use a 3 ms base retry backoff.

The Lua fixtures use synthetic print-catalog fields such as `x-bench-pattern`
and `x-bench-edition`. The baseline performs 18 environment lookups, two
string substitutions, and 16 header writes per RPC across the two proxies.
The hoisted Lua, native, and optional Wasm profiles write the same eight fields
with the same fixture values. The gRPC access logger samples 100% of requests and lists
15 additional request and response headers on the client and 16 on the server.

Results collected before the catalog fixtures were introduced describe the
earlier header set. Header names and value lengths affect HTTP/2 compression
and access-log entry size.

The published fan-in and payload measurements predate the synthetic RPC and
certificate identities. The current fixtures preserve the RPC path length,
serialized message layout and cache-key lengths used in those runs.

## Quickstart (Linux `x86_64`)

```bash
# 1. Extract the exact Istio 1.29.5 Envoy binary for this host architecture
./scripts/extract-envoy.sh

# 2. Build Rust binaries (loadgen, mock_backend, mock_als) — uses vendored protoc
make build

# 3. Generate mTLS certs, render all 9 Envoy profiles, and validate against Envoy
make validate

# 4. Run the full 9-profile ablation matrix at 16k RPS (39 conns, concurrency=16)
TARGET_RPS=16000 CONNECTIONS=39 SERVER_CONCURRENCY=16 DURATION_SECS=30 make matrix
```

### Core Pinning + `perf` Profiling (Linux `x86_64`)

Isolate `envoy-server` on dedicated cores and record a `perf` profile during steady state:

```bash
SERVER_ENVOY_CPUS="0-15" \
CLIENT_ENVOY_CPUS="16-23" \
LOADGEN_CPUS="24-27" \
MOCK_CPUS="28-31" \
SERVER_CONCURRENCY=16 \
CLIENT_CONCURRENCY=8 \
TARGET_RPS=16000 \
DURATION_SECS=30 \
ENABLE_PERF=1 \
PERF_SECS=20 \
./scripts/run-profile.sh 05-l7-prod-full
```

### Testing `os.getenv()` Scaling With Kubernetes `environ` Size

Compare `03-l7-lua-verbatim` with 0 vs. 300 synthetic K8s service-link env vars:

```bash
EXTRA_ENV_COUNT=0   ./scripts/run-profile.sh 03-l7-lua-verbatim
EXTRA_ENV_COUNT=300 ./scripts/run-profile.sh 03-l7-lua-verbatim
EXTRA_ENV_COUNT=300 ./scripts/run-profile.sh 06-opt-lua-hoisted
```

### Two callers sending gRPC to one backend

`scripts/run-fanin.py` sends half the aggregate rate through each of two
outbound Envoys. Both connect over mTLS to one inbound Envoy in front of a
single gRPC service. The runner switches the outbound pair and the inbound
proxy independently between TCP passthrough and full L7. One load generator
drives independent HTTP/2 connection pools and merges the latency histograms
across both callers.

```bash
make build
TARGET_RPS=8500 ./scripts/run-fanin.py
TARGET_RPS=17000 ./scripts/run-fanin.py
```

Defaults are 20 connections per caller, 32 concurrent RPCs per connection,
a 2 KiB value in each request, and a 1,200 µs async sleep in the backend. Set `APP_DELAY_US=0`
for the original immediate-response service. `CLIENT_CPU_QUOTA` applies to
**each** outbound Envoy and `SERVER_CPU_QUOTA` to the inbound Envoy. For
example, `50%` sets a 500 millicore limit using a separate Linux cgroup per
proxy with a 100 ms period. Quota runs require cgroup v2 CPU delegation and
a user systemd manager. `BURST_PERIOD_MS=1000 BURST_DUTY_PERCENT=40` schedules
each second's traffic evenly within its first 400 ms. Both callers use the
same burst phase. The warmup and measurement must span whole burst periods.

Each run reports successful RPC latency, latency from scheduled arrival
including client admission waits, successful RPC/s, errors, and per-caller
p99. The matrix retains proxy stats and CPU throttling counters beside the
per-run measurements. [Measurements and reproduction settings](docs/fanin.md)

The uncapped payload sweep varies `PAYLOAD_BYTES` from 512 to 8,192 at both
aggregate rates. [Request size, p99 and proxy CPU](docs/grpc-payload-sweep.md)

The HTTP/2 connection sweep sends 25,000 RPC/s through the same 40 caller
channels. It counts connections on each inbound Envoy worker and measures
dispatcher loop duration, handler latency and client p99.
[Connection concentration results and reproduction commands](docs/http2-connections.md)

The rate sweep holds the receiver at 21 HTTP/2 connections, varies unary
traffic from 14,000 to 75,000 RPC/s, and pairs sampled outbound and inbound
timings by request ID. [Rate sweep and SMT measurements](docs/http2-rate.md)

### Measuring CPU contention

Every Linux profile samples the node and each Envoy about once per second
during the load generator’s measurement window. Rebuild the load generator
with `make build` after updating. For example, this captures the two-caller
experiment with a separate uncapped cgroup for each proxy:

```bash
CALLERS=2 CONNECTIONS=20 TARGET_RPS=8500 APP_DELAY_US=1200 \
  CLIENT_CONCURRENCY=4 SERVER_CONCURRENCY=8 CLIENT_CPU_QUOTA= SERVER_CPU_QUOTA= \
  ISOLATE_PROXY_CGROUPS=1 OUT_DIR=results/contention ./scripts/run-profile.sh 05-l7-prod-full
```

- **Worker scheduling.** `scheduler.jsonl` contains one record per interval.
  `workers.server` is B’s inbound Envoy. `client` and `client2` are the
  outbound proxies. Each worker’s `cpu_pct` and `runqueue_wait_pct` use one
  logical CPU as the denominator. `runqueue_wait_ms` is its accumulated
  runnable wait charged during the interval. Several waits can contribute
  to that value. [Linux scheduler statistics](https://docs.kernel.org/scheduler/sched-stats.html)
- **CPU pressure.** `cpu_psi_some_pct` uses deltas of the kernel’s `some total`
  counter, divided by actual elapsed time. It covers the host and each
  distinct cgroup v2 scope. By default uncapped proxies inherit the runner’s
  group, labeled `runner_shared`. Its pressure includes other processes in
  the group. `ISOLATE_PROXY_CGROUPS=1` needs a user systemd manager and
  creates one scope per proxy even when CPU quotas are unset. The summary
  records each proxy’s scope, leaf `cpu_max`, observed `throttled_periods`
  (delta of `cpu.stat`’s `nr_throttled`), and allowed logical CPUs.
  [Linux pressure stall information](https://docs.kernel.org/accounting/psi.html)
- **CPU steal.** `cpu_steal_pct` includes the host aggregate (`cpu`) and
  individual logical CPUs (`cpu0`, etc.). This measures guest-visible
  hypervisor steal. Runnable workloads on the same Kubernetes node can
  compete for CPU with zero steal. [Linux CPU counters](https://man7.org/linux/man-pages/man5/proc_stat.5.html)

Compare the trace with `loadgen.latency_intervals` in `result.json` using
the actual `start_unix_ns` and `end_unix_ns` boundaries. Both observers
use the same measurement start and monotonic elapsed time. Sampling delays
can produce longer intervals. Each latency snapshot pools successful
completions of timed RPCs observed since the previous snapshot. Calls that
finish during the subsequent drain still contribute to the full-run p99.
An empty latency interval has a null p99.

The `scheduler` section in `result.json` summarizes the highest interval
percentages. The fan-in CSV exports these peaks and the PSI scope for each
proxy. Unavailable counters are null or absent in the trace and blank in the
CSV. Set `ENABLE_SCHED_METRICS=0` to compare against a run without the
scheduler sampler or interval latency snapshots.

### Testing the CPU request under contention

`SERVER_CPU_WEIGHT` and `CLIENT_CPU_WEIGHT` set the cgroup v2 weight on the
inbound and outbound proxies, respectively. Each weighted proxy runs in a
separate user systemd scope. The scheduler summary records the kernel’s
actual `cpu_weight` and `cpu_max`. The controlled weight experiment competes
with B on four logical CPUs while the callers and backend run on other cores.
[Results and reproduction commands](docs/cpu-weight.md)

### Compare WebAssembly, Lua, and native headers

The optional Rust Proxy-Wasm filter runs in Envoy's V8 runtime. It reads the
native profile's header rules once per worker. Each RPC gets five outbound
request writes, one inbound request write, and two inbound response writes.
All three profiles use mTLS, Istio stats, gRPC access logging, and stdout logging.

At 16,000 unary RPC/s on a Ryzen 9 9950X with Istio 1.32.1, the client and
server proxies together used a median of 1.88 CPU cores with native headers,
2.21 with hoisted Lua, and 2.21 with Wasm. Summed resident memory was 137,
144, and 244 MiB, respectively. Each implementation ran six times, covering
all six orderings. Wasm used more CPU than native headers in every block.

```bash
rustup target add wasm32-unknown-unknown
make wasm-configs
./scripts/run-matrix.sh 06-opt-lua-hoisted 06b-opt-native-headers 06c-opt-wasm-headers
```

Set `ENVOY_BIN` to select a particular Istio proxy build. The module source is
in [wasm-filter/src/lib.rs](wasm-filter/src/lib.rs). On an Istio 1.32 cluster,
a `TrafficExtension` can load the same module and pass it header rules through
the Wasm plugin configuration. [Istio Wasm deployment guide](https://istio.io/latest/docs/tasks/extensibility/wasm-modules/)

## Profiles

Run `python3 configs/render.py --list` to see the nine default profiles and
the optional Wasm profile when its module has been built.

- `00-l4-tcp` — L4 TCP passthrough + STRICT mTLS + TCP ALS (`protocol: tcp` floor)
- `01-l7-bare` — Raw HTTP/2 gRPC HCM + mTLS + header limits + 3ms backoff
- `02-l7-istio-stats` — `01` + Istio `peer_metadata` & `istio.stats` C++ filters
- `03-l7-lua-verbatim` — `02` + per-RPC catalog header mutations
- `04-l7-grpc-als` — `03` + 100%-sampled HTTP gRPC access logging to `:9001`
- `05-l7-prod-full` — `04` + `/dev/stdout` access log
- `06-opt-lua-hoisted` — `05` with per-worker environment lookups and eight catalog header writes
- `06b-opt-native-headers` — `05` with Lua replaced by native `request/response_headers_to_add`
- `06c-opt-wasm-headers` (optional) — the same eight writes in a Rust Proxy-Wasm HTTP filter
- `07-opt-no-als-no-stdout` — Native headers + `istio.stats`, no HTTP ALS, no `/dev/stdout`

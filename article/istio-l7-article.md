# Why we rewrote a service in Rust and still waited 200 ms on Istio

## Why we looked at Istio

Supply Cache Writer turns supplier price updates into cache writes. A record lands on Kafka, a worker turns it into a Dragonfly write, and Istio sits on both sides of that call. We rewrote the worker in Rust to see whether the JVM was the cost. The tail did not move. Both languages were waiting on the same L7 sidecar.

```mermaid
flowchart LR
  kafka["Kafka"]
  jvm["a-poc-base<br/>JVM worker · 4 pods"]
  rust["a-poc-rust<br/>Rust worker · 4 pods"]
  recv["poc-fake-dfly<br/>1 receiver · 16 CPU"]

  kafka --> jvm
  kafka --> rust
  jvm -->|"gRPC :8090<br/>Istio sidecar"| recv
  rust -->|"gRPC :8091<br/>Istio sidecar"| recv
```

Both workers run in the same non-production cluster, four pods at 4 CPU each, reading the same topic from a shared start offset. The JVM lane is the existing Scala worker. The Rust lane is a standalone binary handling the same Kafka-to-gRPC pipeline with no JVM. Both write only to one comparison receiver, on separate ports, so we can check them side by side.

Rust did make the worker much cheaper. Across the comparison window below it held under 0.65 GB of summed app-container RSS across all four pods, against ~4.5–4.6 GB baseline on the JVM. With all fixes in place, a 24-hour average across the four pods sits at 0.5 vCores and 512 MiB on Rust versus 3.1 vCores and 4.4 GiB on the Scala (JVM) worker. Its own internal queue time was a few microseconds. End-to-end write latency stayed in the same band as the JVM anyway: 55–62 ms at the median and 201–222 ms at the 99th percentile. The receiver application used less than one core of the 16 it had in steady state.

Switching the receiver's Service port from `protocol: grpc` (L7) to `protocol: tcp` (L4, still with STRICT mTLS) settled it. Receiver sidecar CPU dropped from about 6.9 vCores to 1.1 vCores. Write latency fell from 55–62 ms p50 and 201–222 ms p99 down to 1.0–1.6 ms p50 and 3.6–3.7 ms p99. Both languages moved together. (Under `tcp`, the orange JVM p50 line quantizes flat onto a 1 ms step while Rust reports sub-millisecond values around 1.6 ms, and each lane hits a separate receiver port.)

Next, we switched back to `protocol: grpc` and doubled the receiver sidecar's Envoy worker threads from `concurrency: 8` to `concurrency: 16`. Write p99 fell to 44–56 ms (p50 down to 6.6–7.9 ms), still more than 10× slower than TCP. Receiver `istio-proxy` CPU also dropped, from about 6.9 vCores to 5.5 vCores.

![Write latency, JVM and Rust, p99 and p50](figures/write-latency-jvm-vs-rust.png)

*End-to-end write latency (log scale), five-minute quantiles across 36 hours (30 Nov 04:00 to 1 Dec 16:00, Singapore time). `protocol: grpc` at concurrency 8 runs until 12:45 (p99 medians 201 ms JVM / 222 ms Rust, p50 55 / 62 ms), `protocol: tcp` until 19:40 (p99 3.7 / 3.6 ms, p50 1.0 / 1.6 ms, with brief pod-roll spikes up to ~27 ms), then `protocol: grpc` at concurrency 16 (p99 44 / 56 ms, p50 6.6 / 7.9 ms, after an opening spike near 170 ms).*

![Receiver CPU, app and istio-proxy](figures/receiver-cpu-app-vs-istio.png)

*One `poc-fake-dfly` receiver pod. The application stays near 0.8–1.0 vCore in steady state (with brief spikes to ~1.7–1.8 vCores during protocol switches and pod rolls). The sidecar sits near 6.9 vCores under `grpc` at concurrency 8, drops to about 1.1 vCores under `tcp`, and settles near 5.5 vCores under `grpc` at concurrency 16 after a brief 8.0 vCore spike on switchover.*

That 200 ms sidecar stall also explains why the JVM looked so heavy in the first band. Under `concurrency: 8`, slow writes backed up in-flight gRPC futures on the JVM heap and drove summed RSS across the four pods up to 13.5 GB. As soon as `tcp` removed the latency wall, JVM RSS flattened into a calm ~4.5–4.6 GB GC sawtooth. It stayed flat under `concurrency: 16` as well, except for a single 12.6 GB spike at 19:40 that lines up vertically with the 170 ms switchover spike in the latency chart. Rust stayed under 0.65 GB throughout (~0.43 GB under `tcp`, ~0.63 GB under `grpc`).

![Worker memory, JVM and Rust](figures/worker-memory-jvm-vs-rust.png)

*App-container RSS, four pods summed, across the same 36-hour window.*

None of the usual Kubernetes explanations fit. CFS CPU throttling was zero on every proxy (no CPU limit is set). CPU steal was zero on these bare-metal EPYC hosts. Average node CPU sat between 18% and 43%, container CPU Pressure Stall Information (PSI) was below 0.35%, and the receiver app answered in under 0.3 ms.

We wanted to know why 8 workers hit 200 ms, why 16 workers cut both latency and total CPU while still sitting near 50 ms, and where those 5.5 to 6.9 Envoy cores were going. Rather than experiment on a shared cluster, we pulled the exact Istio Envoy binary onto a Linux box and built a two-sidecar harness (`istio-l7-grpc-bench`) to take it apart.

## What the cluster metrics already showed

Before running anything locally, two patterns from a longer, ~40-hour `concurrency: 8` soak window (spanning 12k to 31.3k total RPC/s across `:8090` and `:8091`, alongside an earlier `protocol: tcp` baseline) narrowed things down.

First, across every load band, caller outbound Envoy p99 stayed close to 2× receiver inbound Envoy p99:

| Window (40h `c=8` soak) | Total RPC/s | Receiver Envoy CPU | Inbound p50 / p99 | Caller Outbound p99 | Out / In | App write p99 |
|---|---:|---:|---:|---:|---:|---:|
| Earlier `protocol: tcp` baseline | ~14,000 | ~1.0 core | — | — | — | 4.2 ms |
| L7 low | 12,407 | 3.98 cores | 1.8 / 12.6 ms | 24.9 ms | 1.98× | 28.3 ms |
| L7 moderate | 14,087 | 4.66 cores | 1.9 / 19.9 ms | 42.6 ms | 2.14× | 45.8 ms |
| L7 medium | 19,948 | 5.49 cores | 2.7 / 44.3 ms | 93.3 ms | 2.11× | 100.2 ms |
| L7 high | 24,346 | 6.57 cores | 4.4 / 42.6 ms | 86.1 ms | 2.02× | 94.4 ms |
| L7 peak | 31,344 | 8.55 cores | 17.1 / 76.3 ms | 153.9 ms | 2.02× | 166.6 ms |

Dividing receiver Envoy CPU by the RPC rate gives the per-RPC cost on this hardware: 331 µs/RPC at 14,087 RPC/s (4.66 vCores) and 273 µs/RPC at 31,344 RPC/s (8.55 vCores). At roughly 300 µs per RPC, one Envoy worker thread tops out around 3,300 to 3,600 RPC/s. With `concurrency: 8`, the whole sidecar hits a ceiling around 28,000 to 30,000 RPC/s. At 31.3k peak, all eight workers were full (around 8.0 cores on the worker threads plus ~0.55 cores on main, stats, and logging).

Second, even when receiver Envoy averaged only 50% to 65% of its eight workers (4.0 to 5.5 cores), caller pods sending the same RPS (±1%) to the same receiver had very different p99s for the entire ~40-hour soak:

- On the Rust lane (~2,000–2,500 RPC/s per pod), three pods sat at 23–47 ms p99 while one pod stayed at 68–126 ms (2.1×–3.8× higher) for its lifetime.
- On the JVM lane (~2,000–2,500 RPC/s per pod), three pods sat at 21–45 ms while one pod stayed at 53–117 ms (up to 3.7× higher).

They were not sharing a noisy host. When we checked active inbound TCP sockets on the receiver, all eight caller pods combined were talking over only 21 persistent HTTP/2 TCP connections (11 on `:8090`, 10 on `:8091`).

## Breaking down the L7 CPU cost

Those two clues, a ~300 µs per-RPC ceiling and 21 sticky connections, pointed at per-thread CPU saturation. To see where those 300 µs were actually going, we ran a 10-profile ablation matrix (9 standard profiles plus an optional Rust Proxy-Wasm variant) in `istio-l7-grpc-bench` at 16,000 unary RPC/s over mTLS on a bare-metal Ryzen 9 9950X, adding one production feature per step. (The table below ran on Istio 1.32.1; our production Istio 1.29.5 binary measured within 1.4% across the 9 standard profiles.)

| Profile (Istio 1.32.1, 16k unary RPC/s) | Combined proxy cores | p99 (ms) | What changed |
|---|---:|---:|---|
| `00-l4-tcp` | 0.86 | 0.23 | L4 mTLS + TCP Access Log Service (ALS) + stdout |
| `01-l7-bare` | 1.31 | 0.45 | HTTP/2 `HttpConnectionManager` (HCM) + mTLS |
| `02-l7-istio-stats` | 1.49 | 0.61 | + `peer_metadata` and `istio.stats` |
| `03-l7-lua-verbatim` | 1.92 | 0.75 | + per-RPC Lua (18 `os.getenv`, 16 header writes) |
| `04-l7-grpc-als` | 2.26 | 0.87 | + 100%-sampled HTTP gRPC ALS |
| `05-l7-prod-full` | 2.39 | 0.84 | + `/dev/stdout` access log |
| `06-opt-lua-hoisted` | 2.10 | 0.81 | Hoisted env lookups, 8 writes (−12% vs full) |
| `06b-opt-native-headers` | 1.88 | 0.74 | Native `headers_to_add` (−21% vs full) |
| `06c-opt-wasm-headers` | 2.21 | 0.74 | Rust Proxy-Wasm in V8 (+17.6% median CPU, ~106 MiB RSS vs native) |
| `07-opt-no-als-no-stdout` | 1.54 | 0.58 | Native headers + stats, no ALS/stdout (−35% vs full) |

When workers are not saturated, full L7 adds about 0.6 ms to p99, not 180 ms. What it costs is CPU: nearly 3× more combined proxy CPU than L4 mTLS (2.39 vs 0.86 cores here, and ~5× on the single receiver pod in our cluster). Roughly 35% of that full-L7 bill came from optional scripting and access logging: replacing the per-RPC Lua filter with native `request/response_headers_to_add` cut combined proxy CPU by 21% (2.39 to 1.88 cores), and turning off 100%-sampled gRPC ALS and `/dev/stdout` cut another 18% from there (1.88 to 1.54 cores, or 35% off the full-L7 total).

## Profiling `05-l7-prod-full` with Linux `perf`

The ablation table shows how much each layer adds, but not what the CPU is actually executing inside Envoy. We pinned the server sidecar to dedicated cores at 16,000 unary RPC/s and recorded 20 seconds of steady-state CPU cycles at 999 Hz with Linux `perf` on our production Istio 1.29.5 Envoy binary (38,469 samples, 94.35% accounted by self-time; the reproduction command is in the repo README).

Grouping the executing leaf symbols by subsystem:

| Subsystem (server Envoy self-time, Istio 1.29.5) | Share | Representative hot symbols |
|---|---:|---|
| HTTP/2 + nghttp2 + HeaderMap + HCM/Router | 28.01% | `nghttp2_hd_deflate_hd_bufs` (0.87%), `StreamImpl::buildHeaders` (0.66%), `saveHeader` (0.56%), `nghttp2_hd_inflate_hd_nv` (0.48%), `nghttp2_hd_huff_decode` (0.47%), `HeaderValidator::IsValidHeaderValue` (0.43%) |
| Other Envoy C++ (event loop, buffers, absl, std) | 24.90% | `runtimeFeatureEnabled` (0.49%), `MemBlockBuilder::appendData` (0.46%), `Buffer::Slice` drain/charge (0.38%) |
| Kernel / TCP / nf_tables / libc / vdso | 21.10% | `nft_counter_eval` (1.48%), `__memmove_avx512` (1.17%), `vdso` (0.96%), `nft_immediate_eval` (0.86%), `nft_do_chain` (0.85%) |
| tcmalloc / new / delete | 5.22% | `FreeWithHooksOrPerThread` (1.12%), `TCMallocPolicy` (1.67%), `operator new[]` (0.66%), `operator delete[]` (0.62%) |
| `istio.stats` + `Envoy::Stats` + `peer_metadata` | 4.63% | `SymbolTable::join` (1.42%), `IstioStatsFilter::populatePeerInfo` (0.33%), `counterFromStatNameWithTags` (0.23%) |
| gRPC ALS + Protobuf (`access-log-grpc`) | 4.15% | `HttpGrpcAccessLog::emitLog` (0.33%), protobuf `Map` / `HTTPRequestProperties::ByteSizeLong` / `AccessLogCommon::ByteSizeLong` |
| Lua / LuaJIT + `getenv` (`access-log-metadata`) | 3.65% | `libc` `getenv` (0.74%), `lj_alloc_malloc` (0.33%), `lj_str_new` (0.25%), `lj_alloc_free` (0.17%) |
| BoringSSL / TLS / crypto | 1.66% | `aes_gcm_dec_update_vaes_avx512` (0.12%), `SslSocket::doWrite`, `tls_open_record` |
| FileAccessLog + Formatter (`/dev/stdout`) | 1.03% | `FormatterImpl::format` (0.27%), `StreamInfoFormatterProvider` |

BoringSSL and AES-GCM together took 1.66% of server CPU (and L4 already ran mTLS anyway). The real floor is HTTP/2 header compression, validation, header maps, buffer slices, and memory allocation.

The profile is also flat. The single hottest Envoy C++ leaf function in the whole binary (`Envoy::Stats::SymbolTable::join`) is only 1.42% of self-time. There is no single broken function to patch; the cost is spread across hundreds of small per-RPC steps.

Inclusive call stacks (`--children`) show why terminating HTTP/2 is so expensive. Of all samples, 93.2% sit inside `WorkerImpl::threadRoutine` -> `event_base_loop`, 65.8% pass through `NgHttp2Adapter::ProcessBytes` (`nghttp2_session_mem_recv2`), and 49.4% pass through `Http2::ConnectionImpl::onHeaders`. Downstream `ServerConnectionImpl::dispatch` accounts for 33.8% inclusive and upstream `CodecClient::onData` (the plaintext loopback hop to the local app) accounts for 32.4% inclusive. Terminating HTTP/2 at the sidecar means running the full HTTP/2 codec twice per RPC on every proxy.

Finally, Lua and gRPC ALS cost more than their own self-time rows suggest. Lua shows 3.65% self-time (including 0.74% in `getenv` even with zero extra Kubernetes service-link env vars) and gRPC ALS shows 4.15% self-time (about 8.3% inclusive in `emitLog`), yet removing them in the ablation matrix saves far more. Their indirect work (allocations in `tcmalloc`, `memmove` copies, and extra HPACK encoding and decoding for the 16 mutated headers) gets charged to the `HTTP/2`, `tcmalloc`, and `libc` buckets instead.

## What we ruled out

We tested five common explanations against the harness before accepting single-worker saturation:

| Idea | Test | Result |
|---|---|---|
| Payload size | Swept protobuf value from 512 B to 8,192 B (16×) at 8.5k and 17k RPC/s ([payload sweep](https://github.com/REASY/istio-l7-grpc-bench/blob/main/docs/grpc-payload-sweep.md)) | Quiet L7 p99 moved by 0.12 to 0.21 ms (3.35 to 3.47 ms). Envoy forwards protobuf payloads as opaque HTTP/2 `DATA` frames; cost scales with streams, not bytes. |
| Upgrading Istio (1.29.5 to 1.32.1) | 42 interleaved runs across all 9 standard profiles | Full-L7 CPU changed by +1.4%, inside run-to-run noise. |
| Rewriting Lua in Rust/Wasm | 6 randomized blocks comparing hoisted Lua, native headers, and Rust Proxy-Wasm in V8 | Wasm used more CPU than native headers in all 6 blocks (2.21 vs 1.88 median cores, +17.6% on the medians and +19.4% median paired delta) and ~106 MiB more combined RSS (244 vs 137 MiB). |
| Envoy's `oghttp2` codec | Paired toggle on Istio 1.32.1 | Combined proxy CPU went up 22–23% in every pair. |
| `100m` CPU request (`cpu.weight=4`) starvation | Controlled sibling-cgroup contention ([CPU weight test](https://github.com/REASY/istio-l7-grpc-bench/blob/main/docs/cpu-weight.md)) | Weight 4 reproduced 173 ms p99 locally (vs 5.1 ms at weight 100), but drove cgroup CPU PSI to 20–30%. Production container PSI was 0.05–0.35%. |

CFS CPU quotas ([fan-in quota test](https://github.com/REASY/istio-l7-grpc-bench/blob/main/docs/fanin.md)) also reproduce 100–200 ms tails easily when a proxy is capped at 500m and throttled in every period, but production had no CPU limits and zero throttled periods.

## One busy worker, two queues

Envoy runs `concurrency` single-threaded `epoll` workers. Once an inbound listener accepts a TCP connection, that socket, and every HTTP/2 stream multiplexed onto it, stays on that worker thread until the connection closes. For persistent gRPC, that can be 40+ hours.

When the streams pinned to one worker arrive faster than that worker's CPU ceiling, every RPC waits on both sides of the receiver app:

```
Caller sends RPC (Outbound Envoy timer starts)
  │
  ├──▶ [Queue 1] Request sits in receiver's kernel TCP recv buffer waiting for
  │      the busy Envoy worker to read() and decode HTTP/2 HEADERS.
  │      (Inbound Envoy's timer has not started yet.)
  │
  ├──▶ [Receiver app: < 0.3 ms] Handles RPC and replies on loopback
  │
  ├──▶ [Queue 2] Reply waits on the loopback socket for the same busy Envoy
  │      worker to run response filters/logging, encrypt TLS, and flush.
  │      (Inbound Envoy measures this -> ~76 ms at peak)
  │
  ├──▶ [Return transit + outbound proxy read]
  │
  └──▶ Caller receives reply (~154 ms outbound / ~167–180 ms at app)
```

That accounts for all three cluster observations together:

- Outbound p99 sits near 2× inbound p99 because inbound only times Queue 2, while outbound sees Queue 1, Queue 2, and post-flush return time.
- Identical pods diverged by 2×–3.8× for 40 hours because 21 persistent HTTP/2 sockets hashed randomly (`SO_REUSEPORT`) across 8 workers easily put two ~2,500 RPC/s callers onto one ~3,300 RPC/s worker, while the remaining seven workers stayed under 50%.
- At the 31.3k RPC/s peak, every worker averaged ~3,900 RPC/s, so all eight workers saturated at once and every caller pod converged to 167–200 ms.

To reproduce that cliff locally, we first had to account for a ~5× single-thread CPU gap. With our exact Istio 1.29.5 filter chain, empty `http2_protocol_options: {}` (Envoy's `safe_http2_options` defaults), and our real pod count of 42 env vars, a 5.6 GHz bare-metal Zen 5 Ryzen core ran full L7 at 56.9 µs/RPC (~17.5k RPC/s per worker). Our datacenter EPYC nodes (lower clocks, MTU 1500, `iptables`/`conntrack`, full mesh xDS state) run at ~273–331 µs/RPC (~3.3k RPC/s per worker). Sending 8.5k RPC/s across 8 desktop workers barely puts each worker at 6% CPU, which is why our early local runs stayed at 3–4 ms.

Rather than add artificial CPU limits or CFS throttling, we matched the cluster's ~28–30k pod ceiling by running the Istio 1.29.5 Envoy binary with `SERVER_CONCURRENCY=2` (2 Ryzen workers ≈ 8 EPYC workers), 21 persistent inbound HTTP/2 connections, 42 env vars, 0.2 ms backend delay, and uncapped `cpu.weight=100`. Every row below recorded zero errors and zero throttling:

| Scenario | Conns / worker | Achieved RPC/s | App p50 / p99 | Out / In p99 (ratio) | Receiver cores (hot worker) | Epoll loop p99 |
|---|---|---:|---|---|---|---:|
| Cluster L4 (`tcp`, 36h toggle) | — | ~16,000 | 1.0 / 3.7 ms | — | 1.1c | — |
| Cluster L7 peak (`c=8`, 40h soak) | 21 total | 31,344 | 46–49 / 166.6 ms | 153.9 / 76.3 ms (2.02×) | 8.55c (~100%) | — |
| Local L4 (`c=2`, `mif=64`) | 7/14 | 35,001 | 1.6 / 2.0 ms | — | 0.42c (24.6%) | 0.10 ms |
| Local L7 14k (`c=2`, `mif=64`) | 8/13 | 14,000 | 2.2 / 3.5 ms | 3.3 / 2.3 ms (1.43×) | 0.72c (42.0%) | 0.50 ms |
| Local L7 25k (`c=2`, `mif=64`) | 12/9 | 25,000 | 2.8 / 7.3 ms | 6.9 / 4.2 ms (1.63×) | 1.13c (62.5%) | 0.90 ms |
| Local L7 35k (`c=2`, `mif=64`) | 13/8 | 31,317 | 5.0 / 84.0 ms | 78.0 / 40.7 ms (1.92×) | 1.65c (93.8%) | 11.95 ms |
| Local L7 35k (`c=2`, `mif=128`) | 8/13 | 29,160 | 86.4 / 144.0 ms | 136.7 / 62.5 ms (2.19×) | 1.83c (99.7%) | 36.55 ms |
| Local L7 35k (`c=4`, `mif=64`) | 4/2/9/6 | 34,999 | 2.2 / 6.7 ms | 6.5 / 3.5 ms (1.84×) | 1.72c (66.5%) | 0.78 ms |
| Local L7 35k (`c=4`, `mif=128`) | 8/6/4/3 | 35,001 | 3.1 / 40.6 ms | 38.9 / 27.0 ms (1.44×) | 2.27c (78.3%) | 5.12 ms |

Here `c` is inbound `--concurrency`, and `mif` is `loadgen`'s `--max-in-flight-per-conn` (across 21 connections, `mif=64` caps in-flight calls at 1,344 and `mif=128` at 2,688).

With `c=2` and `mif=128`, L7 hit the same ~29–31k wall with zero errors and zero throttling: 144 ms app p99, 136.7 ms outbound vs 62.5 ms inbound (2.19×), 99.7% CPU on the hot worker, and a 36.6 ms epoll loop p99. Doubling to `c=4` (mirroring our `8 -> 16` cluster change) brought throughput back to 35k and cut p99 to 40.6 ms at `mif=128` and 6.7 ms at `mif=64`. Default `SO_REUSEPORT` placement (`8/6/4/3`) still left one busier worker at 78.3% CPU, which is why raising concurrency to 16 on the cluster cut p99 by 4× without getting back to TCP's 3.7 ms.

We also reran the two-connection natural-placement test ([test setup](https://github.com/REASY/istio-l7-grpc-bench/blob/main/docs/http2-connections.md), re-executed with Istio's unlimited circuit breakers applied so the default 1024-request cap would not trip). Simply having two 12.5k RPC/s connections land on the same worker produced 118 ms run p99 (155 ms 1-second peak), 96.3% worker CPU, a 22.7 ms epoll loop, zero errors, and 0.051% container PSI.

## Why doubling workers also dropped CPU

There was still one puzzle left from the receiver CPU chart: why did doubling Envoy from `concurrency: 8` to `concurrency: 16` lower total proxy CPU from 6.9 vCores to 5.5 vCores instead of keeping it flat? Normally adding threads spreads the same work across more cores; it should not make the work 20% cheaper.

We ran the stripped-down `07-opt-no-als-no-stdout` profile on 2 workers at 35,000 offered RPC/s twice, changing only `MAX_IN_FLIGHT`:

- At `mif=64`, Envoy sustained 35,002 RPC/s using 1.10 cores (31.5 µs/RPC), hottest worker at 56.9%, epoll loop at 0.67 ms.
- At `mif=128` (on a quiet host with 0.18% PSI), once a brief queue pushed active concurrent streams past ~1,000 per worker, Envoy's user CPU per RPC more than doubled from 31.5 µs to 68 µs. Both workers pinned at 99.9% CPU (1.998 cores), throughput fell to 29,369 RPC/s, the epoll loop jumped 52× to 34.8 ms, and p99 stayed stuck at 138.2 ms (2.04× out/in, with `P0 = 10 ms`, meaning not a single fast request for the entire 12-second window).

When an HTTP/2 worker builds a deep backlog of active streams, cache thrashing across thousands of live stream, header, and buffer objects plus `nghttp2` queue work roughly doubles CPU cost per RPC. That creates a metastable overload state: the backlog makes each RPC more expensive, which keeps the worker pegged at 100%, which preserves the backlog. Doubling `concurrency: 8` to `16` on the cluster drained that stream queue and gave back ~20% of total proxy CPU.

## What helped

In Istio, `protocol: tcp` (L4) still keeps STRICT mTLS, but Envoy only forwards bytes and load-balances per TCP connection. You give up per-RPC load balancing, L7 routing and retries, and per-RPC metrics and access logs, so multi-replica gRPC backends need client-side balancing (such as a headless Service with gRPC `round_robin`, or connection rotation) to avoid pinning to a subset of pods. Declaring `protocol: grpc` (L7) buys all of those features back, at the cost of parsing HTTP/2 and running the filter chain on every stream.

**Reduce RPC rate (micro-batching) or use `protocol: tcp` when L7 per-RPC routing is not needed.** Moving to 64-item micro-batching cut the RPC rate by 64×. During a later 4× traffic burst (~100,000 items/s combined, ~2,000 batch RPC/s into one receiver pod), L7 inbound p99 stayed at 4.5 ms mean and 21.1 ms max (outbound 22.9–27.5 ms), with the 2× double-queue ratio gone. At MTU 1500, big 64-item batches do shift Envoy from per-RPC overhead to per-byte and per-packet overhead (~2.7–3.0 ms of Envoy CPU per batch RPC and occasional NIC budget exhaustion, `softnet_times_squeezed`, on the receiver), so batch size still has a practical ceiling, but it eliminated the unary wall.

**Cut the optional ~35% L7 tax if you stay on unary gRPC.** Replacing per-RPC Lua header writes with native `request/response_headers_to_add` saved 21% CPU (and beat Proxy-Wasm by 17.6% median CPU and ~106 MiB RSS). Disabling `/dev/stdout` per-RPC access logs and sampling or 64 KiB-batching gRPC ALS saved another 18% from there. That raises every worker's single-thread ceiling without adding pods.

**Fix connection skew and watch per-worker stats.** Setting `connection_balance_config: { exact_balance: {} }` on high-RPS inbound listeners prevents two hot connections from colliding on the same worker for 40 hours (unlike gRPC's `maxConnectionDuration`, which only re-rolls the placement every few hours). On high-RPS gRPC services, pod-wide Envoy CPU averages hide single-worker saturation; track per-thread CPU (`ps -L`) and `dispatcher.loop_duration_us` alongside them.

## Two gotchas if you benchmark Envoy outside Kubernetes

If you build a standalone Envoy harness to test Istio sidecars locally, check these two fields against a real cluster `config_dump`:

1. **Istio disables Envoy's default circuit breakers.** Pilot sets `max_connections`, `max_pending_requests`, `max_requests`, and `max_retries` to `4294967295` (with `track_remaining: true`) on every inbound and outbound cluster. Omitting `circuit_breakers` drops standalone Envoy back to 1024 active requests and 3 retries. Our earlier 60k–75k sweeps hit 651,642 `503 UO` (upstream overflow) errors before workers actually saturated; adding Istio's `4294967295` block dropped errors across all 33 rerun trials to zero.
2. **`peer_metadata` keeps discovery and propagation on the same side.** In Envoy, downstream is who calls this proxy and upstream is who this proxy calls. Outbound sidecars need `upstream_propagation` and `upstream_discovery`; inbound sidecars need `downstream_discovery` and `downstream_propagation`. Swapping the propagation fields silently leaves peer workload labels `unknown` on both proxies.

---

Rewriting Supply Cache Writer in Rust was still worth it. Across four pods over 24 hours, it brought worker CPU from 3.1 to 0.5 vCores, cut memory from 4.4 GiB to 512 MiB, and kept RSS flat even when the sidecar stalled. It just could not fix a latency tail that lived outside the application. When a language rewrite does not move your p99, check whether both languages are standing in the same single-threaded Envoy line.

The configs, Rust load generator, Envoy profiles, and measurement CSVs are all in [`istio-l7-grpc-bench`](https://github.com/REASY/istio-l7-grpc-bench).

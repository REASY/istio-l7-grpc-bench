# gRPC request size through two Istio sidecars

Two simulated client replicas sent unary RPCs over mTLS to one backend on a Linux amd64 Ryzen 9 9950X. Each RPC crossed one outbound Envoy and the shared inbound Envoy. All three proxies used the Istio 1.32.1 binary, with CPU affinity and no CPU quotas. The L4 profile forwarded TCP. The full L7 profile terminated HTTP/2, exchanged peer metadata, recorded statistics, mutated headers in Lua and wrote per-RPC access logs.

Increasing the request value from 512 to 8,192 bytes raised full-L7 p99 from 3.35 to 3.47 ms at 8,500 aggregate RPC/s in the matched quiet-host controls. At 17,000 RPC/s, p99 moved from 3.99 to 4.20 ms and combined proxy CPU went from 2.19 to 2.41 logical cores. The 16-fold change in value size did not reproduce the 170 ms tail seen in production.

## Three interleaved passes

Each entry is the median of three end-to-end RPC p99 measurements in milliseconds. The two callers split the offered rate evenly over 20 connections each. The mock backend used a 1.2 ms async sleep. Each run warmed up for 3 seconds and measured for 12 seconds. Both callers' successful RPCs contribute to each run's p99.

| Value bytes | L4 at 8,500 RPC/s | Full L7 at 8,500 RPC/s | L4 at 17,000 RPC/s | Full L7 at 17,000 RPC/s |
|---:|---:|---:|---:|---:|
| 512 | 3.02 | 3.77 | 2.92 | 5.24 |
| 1,024 | 2.57 | 3.66 | 2.75 | 4.22 |
| 2,048 | 2.94 | 3.59 | 2.95 | 4.01 |
| 4,096 | 2.58 | 3.51 | 2.76 | 4.32 |
| 8,192 | 2.70 | 3.49 | 2.93 | 4.17 |

These 60 runs completed 9,179,992 timed calls with zero RPC errors and zero recorded upstream retries. The measured background CPU averaged a median of 1.54 logical cores across runs and reached 20.30 cores in one run. At 8,500 RPC/s and 2,048 bytes, one full-L7 trial reached 131.58 ms p99 alongside 12.70 cores of background CPU. The other two measured 3.59 and 3.34 ms. The CSV identifies this three-pass dataset with `attempt=1` and includes the CPU measurements for each trial. [Per-run measurements](grpc-payload-measurements.csv)

| Value bytes | L4 cores at 8,500 RPC/s | Full-L7 cores at 8,500 RPC/s | L4 cores at 17,000 RPC/s | Full-L7 cores at 17,000 RPC/s |
|---:|---:|---:|---:|---:|
| 512 | 0.49 | 1.40 | 0.87 | 2.52 |
| 1,024 | 0.50 | 1.29 | 0.88 | 2.31 |
| 2,048 | 0.56 | 1.41 | 0.90 | 2.26 |
| 4,096 | 0.53 | 1.46 | 0.93 | 2.39 |
| 8,192 | 0.55 | 1.54 | 1.04 | 2.62 |

CPU is the median of the three per-run sums across the two outbound Envoys and the inbound Envoy. At 17,000 RPC/s, increasing the value from 512 to 8,192 bytes raises request-value bandwidth from 8.7 to 139.3 MB/s (decimal). The largest case alone exceeds the capacity of a 1 Gb/s link in the request direction, before protocol overhead. These tests used loopback.

## Quiet-host controls

As a check on background load, we took the first qualifying observation for each size, rate and path from the chronological CSV. This gives one trial per cell. The three-run medians above include all three original passes. The runner used only CPU activity to select the quiet trials. Each of the 20 combinations had one or two qualifying trials. We ended the additional sampling after the host exceeded the pre-run CPU limits on 149 consecutive checks over approximately 15 minutes. [All 89 attempts](grpc-payload-measurements.csv)

| Value bytes | L4 p99 at 8,500 RPC/s (ms) | Full-L7 p99 at 8,500 RPC/s (ms) | L4 p99 at 17,000 RPC/s (ms) | Full-L7 p99 at 17,000 RPC/s (ms) |
|---:|---:|---:|---:|---:|
| 512 | 2.491 | 3.345 | 2.673 | 3.985 |
| 1,024 | 2.551 | 3.313 | 2.707 | 3.875 |
| 2,048 | 2.521 | 3.325 | 2.713 | 3.855 |
| 4,096 | 2.583 | 3.513 | 2.749 | 4.315 |
| 8,192 | 2.551 | 3.471 | 2.773 | 4.199 |

| Value bytes | L4 cores at 8,500 RPC/s | Full-L7 cores at 8,500 RPC/s | L4 cores at 17,000 RPC/s | Full-L7 cores at 17,000 RPC/s |
|---:|---:|---:|---:|---:|
| 512 | 0.462 | 1.256 | 0.828 | 2.186 |
| 1,024 | 0.461 | 1.308 | 0.830 | 2.315 |
| 2,048 | 0.466 | 1.269 | 0.868 | 2.216 |
| 4,096 | 0.511 | 1.331 | 0.855 | 2.060 |
| 8,192 | 0.530 | 1.541 | 0.964 | 2.414 |

The runner checked the host for two seconds before each trial. Qualifying trials had at most 1.5 busy cores host-wide and 0.75 on B’s CPU set before launch. Over ten seconds during measurement, background work could average at most 1.5 cores host-wide and 0.75 on B’s CPU set, with a maximum one-second host peak of 3 cores. Background CPU is estimated by subtracting the benchmark processes’ CPU from host busy CPU. Across all 33 qualifying observations, the median background usage was 0.51 cores and the highest run average was 1.37. Select `quiet_qualified=1` in the CSV to see every qualifying observation.

## What the sizes mean

`PAYLOAD_BYTES` sets the length of the protobuf `SetCacheRequest.value` field. The caller filled it with repeated `x` bytes and used no gRPC message compression. The key and expiry added 31–35 bytes of protobuf data for the keys in these runs. Each unary request also had a five-byte gRPC prefix. For example, a 512-byte value produced a 548–552-byte gRPC request message, and an 8,192-byte value produced 8,228–8,232 bytes. HTTP/2 headers, frame headers, trailers and transport overhead are additional. The successful response serialized to an empty protobuf message and used a five-byte gRPC prefix at every size. [Request and response schema](../proto/cache_model.proto) · [gRPC over HTTP/2](https://github.com/grpc/grpc/blob/master/doc/PROTOCOL-HTTP2.md)

## What the proxies read

Istio treats a service port declared as `grpc` as HTTP/2. The sidecar can route on the RPC service and method in `:path` and read the gRPC status from response trailers. In the tested profile the sidecars forwarded the serialized protobuf fields as opaque bytes. The backend decoded the key, value and expiry. The Lua filter only accessed headers. [Istio protocol selection](https://istio.io/latest/docs/ops/configuration/traffic-management/protocol-selection/) · [Benchmark filters](../configs/render.py)

Message counting and field decoding are separate operations. Envoy’s optional gRPC statistics filter recognizes message boundaries from the five-byte envelope. The Istio stats filter in this build can consume those counts when the gRPC statistics filter supplies them. This benchmark enabled `istio.stats` alone for those statistics. A filter explicitly configured with application descriptors, such as the gRPC–JSON transcoder, can interpret protobuf fields. [Envoy gRPC statistics](https://www.envoyproxy.io/docs/envoy/latest/configuration/http/http_filters/grpc_stats_filter) · [Istio stats implementation in this build](https://github.com/envoyproxy/envoy/blob/ff15c47777cf84374435b5631b1c1937a7e206f7/contrib/istio/filters/http/istio_stats/source/istio_stats.cc#L947-L959) · [Envoy gRPC–JSON transcoder](https://www.envoyproxy.io/docs/envoy/latest/configuration/http/http_filters/grpc_json_transcoder_filter)

## Run the workload

Build the binaries and set the CPU masks for this host as in the [two-caller comparison](fanin.md#reproduce-the-comparison). The command below runs one pass at both aggregate rates. The measured sweep varied size order between passes and alternated which profile went first.

```bash
export CALLERS=2 CONNECTIONS=20 MAX_IN_FLIGHT=32 APP_DELAY_US=1200
export CLIENT_CONCURRENCY=4 SERVER_CONCURRENCY=8 WARMUP_SECS=3 DURATION_SECS=12
export CLIENT_CPU_QUOTA= SERVER_CPU_QUOTA= BURST_PERIOD_MS=0 BURST_DUTY_PERCENT=100
for size in 512 1024 2048 4096 8192; do
  for rate in 8500 17000; do
    for profile in 00-l4-tcp 05-l7-prod-full; do
      PAYLOAD_BYTES="$size" TARGET_RPS="$rate" ./scripts/run-profile.sh "$profile"
    done
  done
done
```

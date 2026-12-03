use clap::Parser;
use hdrhistogram::Histogram;
use istio_l7_grpc_bench::cache::{
    model::{SetCacheRequest, SetCacheStatus},
    service::catalog_cache_api_client::CatalogCacheApiClient,
};
use serde::Serialize;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::sync::Semaphore;
use tonic::transport::Endpoint;

#[derive(Parser, Debug)]
#[command(
    about = "Multi-connection rate-controlled gRPC load generator for Istio L7 vs L4 benchmark"
)]
struct Args {
    /// Target endpoint (e.g. http://127.0.0.1:15001 for envoy-client)
    #[arg(long, default_value = "http://127.0.0.1:15001")]
    target: String,

    /// Optional second caller's outbound proxy, with channels assigned round robin
    #[arg(long)]
    second_target: Option<String>,

    /// Independent HTTP/2 TCP connections per caller
    #[arg(long, default_value_t = 39)]
    connections: usize,

    /// Total channels across all callers, alternating callers when the count is odd
    #[arg(long, conflicts_with = "connections")]
    total_connections: Option<usize>,

    /// Target aggregate RPS across all connections (0 = max throughput closed-loop)
    #[arg(long, default_value_t = 16000)]
    target_rps: u64,

    /// Period of synchronized caller bursts in ms (0 = evenly paced arrivals)
    #[arg(long, default_value_t = 0)]
    burst_period_ms: u64,

    /// Percentage of each burst period during which arrivals are scheduled
    #[arg(long, default_value_t = 100, value_parser = clap::value_parser!(u32).range(1..=100))]
    burst_duty_percent: u32,

    /// Max concurrent in-flight RPCs per connection
    #[arg(long, default_value_t = 32)]
    max_in_flight_per_conn: usize,

    /// Uncompressed size of the SetCacheRequest.value field in bytes
    #[arg(long, default_value_t = 2048)]
    payload_bytes: usize,

    /// Warmup duration in seconds (excluded from latency stats)
    #[arg(long, default_value_t = 5)]
    warmup_secs: u64,

    /// Measurement duration in seconds
    #[arg(long, default_value_t = 30)]
    duration_secs: u64,

    /// Optional JSON output path
    #[arg(long)]
    out_json: Option<PathBuf>,

    /// Publish measurement start (Unix ns) for the Linux observer and record interval p99s
    #[arg(long)]
    measurement_start_file: Option<PathBuf>,

    /// Number of Tokio worker threads
    #[arg(long, default_value_t = 4)]
    worker_threads: usize,
}

#[derive(Serialize)]
struct LatencyStats {
    p50_ms: f64,
    p95_ms: f64,
    p99_ms: f64,
    p999_ms: f64,
    max_ms: f64,
    mean_ms: f64,
}

#[derive(Serialize)]
struct BenchSummary {
    target: String,
    connections: usize,
    target_rps: u64,
    burst_period_ms: u64,
    burst_duty_percent: u32,
    payload_bytes: usize,
    duration_secs: f64,
    ok_requests: u64,
    err_requests: u64,
    achieved_rps: f64,
    latency: LatencyStats,
    #[serde(skip_serializing_if = "Option::is_none")]
    latency_intervals: Option<Vec<LatencyInterval>>,
    scheduled: Option<ScheduledStats>,
    callers: Vec<CallerStats>,
    per_conn_p99_min_ms: f64,
    per_conn_p99_max_ms: f64,
    per_conn_p99_ratio: f64,
}

#[derive(Serialize)]
struct ScheduledStats {
    planned_requests: u64,
    ok_requests: u64,
    err_requests: u64,
    latency: LatencyStats,
}

#[derive(Serialize)]
struct CallerStats {
    target: String,
    ok_requests: u64,
    err_requests: u64,
    p99_ms: f64,
}

#[derive(Serialize)]
struct LatencyInterval {
    start_unix_ns: u64,
    end_unix_ns: u64,
    ok_completions: u64,
    p99_ms: Option<f64>,
}

// Read the existing histograms at interval boundaries so the RPC hot path
// needs no additional clock, lock or histogram update.
async fn observe_latency(
    sources: Vec<Arc<Mutex<Samples>>>,
    start: Instant,
    start_unix_ns: u64,
    duration: u64,
) -> Vec<LatencyInterval> {
    let mut previous = histogram();
    let mut from_ns = start_unix_ns;
    let mut intervals = Vec::new();
    let mut second = 1;
    while second <= duration {
        tokio::time::sleep_until((start + Duration::from_secs(second)).into()).await;
        let mut cumulative = histogram();
        for source in &sources {
            cumulative
                .add(&source.lock().expect("sample mutex poisoned").rpc)
                .expect("matching histogram bounds");
        }
        let elapsed = start.elapsed();
        let to_ns = start_unix_ns + elapsed.as_nanos() as u64;
        let mut interval = cumulative.clone();
        interval
            .subtract(&previous)
            .expect("cumulative sample counts");
        previous = cumulative;
        intervals.push(LatencyInterval {
            start_unix_ns: from_ns,
            end_unix_ns: to_ns,
            ok_completions: interval.len(),
            p99_ms: (!interval.is_empty()).then(|| us_to_ms(interval.value_at_quantile(0.99))),
        });
        from_ns = to_ns;
        second = (second + 1).max(elapsed.as_secs() + 1);
    }
    intervals
}

fn histogram() -> Histogram<u64> {
    Histogram::new_with_bounds(1, 60_000_000, 3).expect("valid histogram bounds")
}

#[derive(Debug)]
struct Samples {
    rpc: Histogram<u64>,
    scheduled: Histogram<u64>,
    errors: u64,
    scheduled_errors: u64,
}

fn arrival_offset(offset_ns: u64, period_ns: u64, duty_percent: u32) -> Duration {
    let ns = if period_ns == 0 {
        offset_ns
    } else {
        let phase = offset_ns % period_ns;
        let within_burst = u128::from(phase) * u128::from(duty_percent) / 100;
        offset_ns - phase + within_burst as u64
    };
    Duration::from_nanos(ns)
}

impl Samples {
    fn new() -> Self {
        Self {
            rpc: histogram(),
            scheduled: histogram(),
            errors: 0,
            scheduled_errors: 0,
        }
    }
}

fn latency_stats(hist: &Histogram<u64>) -> LatencyStats {
    LatencyStats {
        p50_ms: us_to_ms(hist.value_at_quantile(0.50)),
        p95_ms: us_to_ms(hist.value_at_quantile(0.95)),
        p99_ms: us_to_ms(hist.value_at_quantile(0.99)),
        p999_ms: us_to_ms(hist.value_at_quantile(0.999)),
        max_ms: us_to_ms(hist.max()),
        mean_ms: hist.mean() / 1000.0,
    }
}

fn us_to_ms(us: u64) -> f64 {
    (us as f64) / 1000.0
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args = Args::parse();
    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(args.worker_threads)
        .enable_all()
        .build()?;

    rt.block_on(async move {
        let payload = vec![b'x'; args.payload_bytes];
        if args.connections == 0 || args.max_in_flight_per_conn == 0 || args.duration_secs == 0 {
            return Err(
                "connections, max-in-flight-per-conn and duration-secs must be positive".into(),
            );
        }
        if args.burst_duty_percent < 100 && (args.burst_period_ms == 0 || args.target_rps == 0) {
            return Err("burst duty below 100 requires a positive period and target RPS".into());
        }
        let period_ns = args
            .burst_period_ms
            .checked_mul(1_000_000)
            .ok_or("burst period out of range")?;
        let whole_periods = |seconds| {
            Duration::from_secs(seconds)
                .as_millis()
                .is_multiple_of(u128::from(args.burst_period_ms))
        };
        if args.burst_duty_percent < 100
            && (!whole_periods(args.warmup_secs) || !whole_periods(args.duration_secs))
        {
            return Err("warmup and measurement must contain whole burst periods".into());
        }
        let mut targets = vec![args.target.clone()];
        targets.extend(args.second_target);
        let total_connections = args
            .total_connections
            .unwrap_or(args.connections * targets.len());
        if total_connections < targets.len() {
            return Err("each caller needs at least one connection".into());
        }
        let mut clients = Vec::with_capacity(total_connections);
        for conn in 0..total_connections {
            let endpoint = Endpoint::from_shared(targets[conn % targets.len()].clone())?
                .tcp_nodelay(true)
                .http2_adaptive_window(true)
                .connect_timeout(Duration::from_secs(5));
            let channel = endpoint.connect().await?;
            clients.push(CatalogCacheApiClient::new(channel));
        }

        let start = Instant::now();
        let measure_start = start + Duration::from_secs(args.warmup_secs);
        let measure_end = measure_start + Duration::from_secs(args.duration_secs);
        let measure_start_unix_ns = (SystemTime::now().duration_since(UNIX_EPOCH)?
            + Duration::from_secs(args.warmup_secs))
        .as_nanos() as u64;
        if let Some(path) = &args.measurement_start_file {
            std::fs::write(path, measure_start_unix_ns.to_string())?;
        }

        let mut handles = Vec::with_capacity(total_connections);
        let mut latency_sources = Vec::new();

        let per_conn_rps = if args.target_rps == 0 {
            0.0
        } else {
            (args.target_rps as f64) / (total_connections as f64)
        };

        for (conn_idx, client) in clients.into_iter().enumerate() {
            let payload = payload.clone();
            let max_in_flight = args.max_in_flight_per_conn;
            let hist = Arc::new(Mutex::new(Samples::new()));
            if args.measurement_start_file.is_some() {
                latency_sources.push(Arc::clone(&hist));
            }

            handles.push(tokio::spawn(async move {
                let sem = Arc::new(Semaphore::new(max_in_flight));
                let mut req_seq: u64 = 0;

                // Stagger start across connections to avoid synchronized tick bursts.
                let interval_ns = if per_conn_rps > 0.0 {
                    (1_000_000_000.0 / per_conn_rps).max(1.0)
                } else {
                    0.0
                };
                let stagger_ns = if interval_ns > 0.0 {
                    ((conn_idx as f64) / (total_connections as f64) * interval_ns) as u64
                } else {
                    0
                };
                let mut inflight = Vec::new();

                loop {
                    let now = Instant::now();
                    if now >= measure_end {
                        break;
                    }

                    let due = (interval_ns > 0.0).then(|| {
                        let offset = stagger_ns + (req_seq as f64 * interval_ns) as u64;
                        start + arrival_offset(offset, period_ns, args.burst_duty_percent)
                    });
                    if let Some(scheduled) = due {
                        if scheduled > now {
                            if scheduled >= measure_end {
                                break;
                            }
                            tokio::time::sleep_until(tokio::time::Instant::from_std(scheduled))
                                .await;
                        }
                    }

                    let permit = match Arc::clone(&sem).acquire_owned().await {
                        Ok(p) => p,
                        Err(_) => break,
                    };
                    if Instant::now() >= measure_end {
                        break;
                    }

                    let mut c = client.clone();
                    let h = Arc::clone(&hist);
                    let req = SetCacheRequest {
                        key: format!("item:100:{}:{}:series01:A", conn_idx, req_seq),
                        value: payload.clone(),
                        expires_at: 1800,
                    };
                    req_seq += 1;

                    let jh = tokio::spawn(async move {
                        let _permit = permit;
                        let t0 = Instant::now();
                        let res = c.store_record_with_ttl(req).await;
                        let done = Instant::now();
                        let success = matches!(res, Ok(resp)
                            if resp.get_ref().status == SetCacheStatus::Success as i32);
                        let mut samples = h.lock().expect("sample mutex poisoned");
                        if t0 >= measure_start && t0 < measure_end {
                            if success {
                                samples
                                    .rpc
                                    .saturating_record((done - t0).as_micros().max(1) as u64);
                            } else {
                                samples.errors += 1;
                            }
                        }
                        if let Some(arrival) =
                            due.filter(|t| *t >= measure_start && *t < measure_end)
                        {
                            if success {
                                let elapsed = (done - arrival).as_micros().max(1) as u64;
                                samples.scheduled.saturating_record(elapsed);
                            } else {
                                samples.scheduled_errors += 1;
                            }
                        }
                    });
                    inflight.push(jh);
                    if inflight.len() >= max_in_flight * 4 {
                        inflight.retain(|j| !j.is_finished());
                    }
                }

                for jh in inflight {
                    let _ = jh.await;
                }

                hist
            }));
        }

        let latency_intervals = if latency_sources.is_empty() {
            None
        } else {
            Some(
                observe_latency(
                    latency_sources,
                    measure_start,
                    measure_start_unix_ns,
                    args.duration_secs,
                )
                .await,
            )
        };
        let mut merged = histogram();
        let mut scheduled = histogram();
        let mut scheduled_errors = 0;
        let mut groups: Vec<_> = targets.iter().map(|_| (histogram(), 0)).collect();
        let mut p99s = Vec::with_capacity(total_connections);
        for (index, handle) in handles.into_iter().enumerate() {
            let samples = Arc::try_unwrap(handle.await?)
                .expect("all tasks joined")
                .into_inner()
                .expect("sample mutex poisoned");
            let (group, errors) = &mut groups[index % targets.len()];
            *errors += samples.errors;
            group.add(&samples.rpc)?;
            scheduled.add(&samples.scheduled)?;
            scheduled_errors += samples.scheduled_errors;
            if !samples.rpc.is_empty() {
                p99s.push(us_to_ms(samples.rpc.value_at_quantile(0.99)));
                merged.add(&samples.rpc)?;
            }
        }

        let callers: Vec<_> = targets
            .into_iter()
            .zip(groups)
            .map(|(target, (hist, err_requests))| CallerStats {
                target,
                ok_requests: hist.len(),
                err_requests,
                p99_ms: us_to_ms(hist.value_at_quantile(0.99)),
            })
            .collect();
        let ok = merged.len();
        let err = callers.iter().map(|c| c.err_requests).sum();
        let dur = args.duration_secs as f64;
        let achieved_rps = (ok as f64) / dur;

        let min_p99 = p99s.iter().copied().fold(f64::INFINITY, f64::min);
        let max_p99 = p99s.iter().copied().fold(0.0_f64, f64::max);
        let ratio = if min_p99 > 0.0 && min_p99.is_finite() {
            max_p99 / min_p99
        } else {
            1.0
        };

        let summary = BenchSummary {
            target: args.target,
            connections: total_connections,
            target_rps: args.target_rps,
            burst_period_ms: args.burst_period_ms,
            burst_duty_percent: args.burst_duty_percent,
            payload_bytes: args.payload_bytes,
            duration_secs: dur,
            ok_requests: ok,
            err_requests: err,
            achieved_rps,
            latency: latency_stats(&merged),
            latency_intervals,
            scheduled: (args.target_rps > 0).then(|| ScheduledStats {
                planned_requests: args.target_rps * args.duration_secs,
                ok_requests: scheduled.len(),
                err_requests: scheduled_errors,
                latency: latency_stats(&scheduled),
            }),
            callers,
            per_conn_p99_min_ms: if min_p99.is_finite() { min_p99 } else { 0.0 },
            per_conn_p99_max_ms: max_p99,
            per_conn_p99_ratio: ratio,
        };

        let json = serde_json::to_string_pretty(&summary)?;
        if let Some(path) = args.out_json {
            std::fs::write(path, &json)?;
        }
        println!("{}", json);
        Ok(())
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bursts_keep_the_number_of_arrivals_and_preserve_the_next_period_boundary() {
        let uniform = [0, 25, 50, 75, 100, 125];
        let offsets = |period, duty| uniform.map(|ns| arrival_offset(ns, period, duty).as_nanos());
        assert_eq!(offsets(0, 100), [0, 25, 50, 75, 100, 125]);
        assert_eq!(offsets(100, 40), [0, 10, 20, 30, 100, 110]);
    }
}

use clap::Parser;
use istio_l7_grpc_bench::cache::{
    model::{SetCacheRequest, SetCacheResponse, SetCacheStatus},
    service::catalog_cache_api_server::{CatalogCacheApi, CatalogCacheApiServer},
};
use serde::Serialize;
use std::io::{BufWriter, Write};
use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::signal;
use tonic::{transport::Server, Request, Response, Status};

#[derive(Parser, Debug)]
#[command(about = "Mock catalog cache gRPC backend")]
struct Args {
    /// Listen address (plaintext h2c, behind envoy-server)
    #[arg(long, default_value = "127.0.0.1:18091")]
    listen: SocketAddr,

    /// Optional artificial handler delay in microseconds
    #[arg(long, default_value_t = 0)]
    delay_us: u64,

    /// Optional path to write JSON counters on shutdown
    #[arg(long)]
    stats_out: Option<PathBuf>,

    /// Write arrival time and handler duration for one in 64 requests
    #[arg(long)]
    handler_samples_out: Option<PathBuf>,

    /// Number of Tokio worker threads
    #[arg(long, default_value_t = 4)]
    worker_threads: usize,
}

#[derive(Default)]
struct Counters {
    requests: AtomicU64,
    bytes_received: AtomicU64,
}

#[derive(Serialize)]
struct StatsSnapshot {
    requests: u64,
    bytes_received: u64,
}

struct MockBackend {
    counters: Arc<Counters>,
    delay_us: u64,
    samples: Option<Arc<Mutex<Vec<(SystemTime, Duration)>>>>,
}

#[tonic::async_trait]
impl CatalogCacheApi for MockBackend {
    async fn store_record_with_ttl(
        &self,
        request: Request<SetCacheRequest>,
    ) -> Result<Response<SetCacheResponse>, Status> {
        let req = request.into_inner();
        let index = self.counters.requests.fetch_add(1, Ordering::Relaxed);
        let timing = self
            .samples
            .as_ref()
            .filter(|_| index % 64 == 0)
            .map(|samples| (samples, SystemTime::now(), Instant::now()));
        self.counters
            .bytes_received
            .fetch_add((req.key.len() + req.value.len()) as u64, Ordering::Relaxed);

        if self.delay_us > 0 {
            tokio::time::sleep(Duration::from_micros(self.delay_us)).await;
        }

        let response = Response::new(SetCacheResponse {
            status: SetCacheStatus::Success as i32,
            msg: String::new(),
        });
        if let Some((samples, start, clock)) = timing {
            let duration = clock.elapsed();
            samples.lock().unwrap().push((start, duration));
        }
        Ok(response)
    }
}

async fn shutdown_signal() {
    let ctrl_c = async {
        let _ = signal::ctrl_c().await;
    };
    #[cfg(unix)]
    let terminate = async {
        if let Ok(mut sig) = signal::unix::signal(signal::unix::SignalKind::terminate()) {
            sig.recv().await;
        }
    };
    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    tokio::select! {
        _ = ctrl_c => {},
        _ = terminate => {},
    }
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let args = Args::parse();
    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(args.worker_threads)
        .enable_all()
        .build()?;

    rt.block_on(async move {
        let counters = Arc::new(Counters::default());
        let samples = args
            .handler_samples_out
            .as_ref()
            .map(|_| Arc::new(Mutex::new(Vec::new())));
        let svc = MockBackend {
            counters: Arc::clone(&counters),
            delay_us: args.delay_us,
            samples: samples.clone(),
        };

        eprintln!("mock_backend listening on {}", args.listen);
        Server::builder()
            .http2_adaptive_window(Some(true))
            .concurrency_limit_per_connection(8192)
            .add_service(CatalogCacheApiServer::new(svc))
            .serve_with_shutdown(args.listen, shutdown_signal())
            .await?;

        let snap = StatsSnapshot {
            requests: counters.requests.load(Ordering::Relaxed),
            bytes_received: counters.bytes_received.load(Ordering::Relaxed),
        };
        if let Some(path) = args.stats_out {
            std::fs::write(path, serde_json::to_string_pretty(&snap)?)?;
        }
        if let (Some(path), Some(samples)) = (args.handler_samples_out, samples) {
            let mut out = BufWriter::new(std::fs::File::create(path)?);
            writeln!(out, "start_unix_ns,duration_us")?;
            for (start, elapsed) in samples.lock().unwrap().iter() {
                writeln!(
                    out,
                    "{},{}",
                    start.duration_since(UNIX_EPOCH)?.as_nanos(),
                    elapsed.as_micros()
                )?;
            }
            out.flush()?;
        }
        eprintln!(
            "mock_backend shutdown: requests={} bytes_received={}",
            snap.requests, snap.bytes_received
        );
        Ok(())
    })
}

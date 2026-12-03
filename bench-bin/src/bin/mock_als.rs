use clap::Parser;
use istio_l7_grpc_bench::envoy::service::accesslog::v3::{
    access_log_service_server::{AccessLogService, AccessLogServiceServer},
    stream_access_logs_message::LogEntries,
    StreamAccessLogsMessage, StreamAccessLogsResponse,
};
use serde::Serialize;
use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use tokio::signal;
use tokio_stream::StreamExt;
use tonic::{transport::Server, Request, Response, Status, Streaming};

#[derive(Parser, Debug)]
#[command(about = "High-throughput Envoy AccessLogService v3 sink for benchmark access logs")]
struct Args {
    /// Listen address
    #[arg(long, default_value = "127.0.0.1:9001")]
    listen: SocketAddr,

    /// Optional path to write JSON counters on shutdown
    #[arg(long)]
    stats_out: Option<PathBuf>,

    /// Number of Tokio worker threads
    #[arg(long, default_value_t = 2)]
    worker_threads: usize,
}

#[derive(Default)]
struct AlsCounters {
    streams: AtomicU64,
    batches: AtomicU64,
    http_entries: AtomicU64,
    tcp_entries: AtomicU64,
    entry_bytes: AtomicU64,
}

#[derive(Serialize)]
struct AlsSnapshot {
    streams: u64,
    batches: u64,
    http_entries: u64,
    tcp_entries: u64,
    entry_bytes: u64,
}

struct MockAls {
    counters: Arc<AlsCounters>,
}

#[tonic::async_trait]
impl AccessLogService for MockAls {
    async fn stream_access_logs(
        &self,
        request: Request<Streaming<StreamAccessLogsMessage>>,
    ) -> Result<Response<StreamAccessLogsResponse>, Status> {
        self.counters.streams.fetch_add(1, Ordering::Relaxed);
        let mut stream = request.into_inner();
        while let Some(msg) = stream.next().await {
            match msg {
                Ok(batch) => {
                    self.counters.batches.fetch_add(1, Ordering::Relaxed);
                    match batch.log_entries {
                        Some(LogEntries::HttpLogs(http)) => {
                            let count = http.log_entry.len() as u64;
                            let bytes: u64 = http.log_entry.iter().map(|e| e.len() as u64).sum();
                            self.counters.http_entries.fetch_add(count, Ordering::Relaxed);
                            self.counters.entry_bytes.fetch_add(bytes, Ordering::Relaxed);
                        }
                        Some(LogEntries::TcpLogs(tcp)) => {
                            let count = tcp.log_entry.len() as u64;
                            let bytes: u64 = tcp.log_entry.iter().map(|e| e.len() as u64).sum();
                            self.counters.tcp_entries.fetch_add(count, Ordering::Relaxed);
                            self.counters.entry_bytes.fetch_add(bytes, Ordering::Relaxed);
                        }
                        None => {}
                    }
                }
                Err(_) => break,
            }
        }
        Ok(Response::new(StreamAccessLogsResponse {}))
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
        let counters = Arc::new(AlsCounters::default());
        let svc = MockAls {
            counters: Arc::clone(&counters),
        };

        eprintln!("mock_als listening on {}", args.listen);
        Server::builder()
            .http2_adaptive_window(Some(true))
            .max_frame_size(Some(1024 * 1024))
            .add_service(
                AccessLogServiceServer::new(svc)
                    .max_decoding_message_size(64 * 1024 * 1024),
            )
            .serve_with_shutdown(args.listen, shutdown_signal())
            .await?;

        let snap = AlsSnapshot {
            streams: counters.streams.load(Ordering::Relaxed),
            batches: counters.batches.load(Ordering::Relaxed),
            http_entries: counters.http_entries.load(Ordering::Relaxed),
            tcp_entries: counters.tcp_entries.load(Ordering::Relaxed),
            entry_bytes: counters.entry_bytes.load(Ordering::Relaxed),
        };
        if let Some(path) = args.stats_out {
            std::fs::write(path, serde_json::to_string_pretty(&snap)?)?;
        }
        eprintln!(
            "mock_als shutdown: streams={} batches={} http_entries={} tcp_entries={} entry_bytes={}",
            snap.streams, snap.batches, snap.http_entries, snap.tcp_entries, snap.entry_bytes
        );
        Ok(())
    })
}

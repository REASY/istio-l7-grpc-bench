#!/usr/bin/env python3
"""Compare two outbound sidecars feeding one inbound sidecar over mTLS."""

import argparse
import csv
import hashlib
import json
import os
import platform
import subprocess
import tempfile
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[1]
PROFILES = {"L4": "00-l4-tcp", "L7": "05-l7-prod-full"}
# Rotate a balanced four-treatment order, including both mixed paths.
ORDERS = (
    ("L4-L4", "L4-L7", "L7-L7", "L7-L4"),
    ("L4-L7", "L7-L4", "L4-L4", "L7-L7"),
    ("L7-L4", "L7-L7", "L4-L7", "L4-L4"),
    ("L7-L7", "L4-L4", "L7-L4", "L4-L7"),
)


def throttle_pct(run, side):
    end = run / f"{side}-end.stat"
    if not end.exists():
        return None
    start = run / f"{side}-start.stat"
    a, b = [dict(line.split() for line in p.read_text().splitlines()) for p in (start, end)]
    periods = int(b["nr_periods"]) - int(a["nr_periods"])
    throttled = int(b["nr_throttled"]) - int(a["nr_throttled"])
    return round(100 * throttled / periods, 1) if periods else None


def measure(run, block, path):
    data = json.loads((run / "result.json").read_text())
    load = data["loadgen"]
    scheduled = load["scheduled"]
    callers = load["callers"]
    if len(callers) != 2 or not all(c["ok_requests"] for c in callers):
        raise RuntimeError(f"Both callers must complete RPCs. See {run}")
    # These are lifetime counters, including warm-up. Exclude the ALS cluster.
    retries = 0
    handshakes = 0
    for side in ("client", "client2", "server"):
        stats = (run / f"envoy-{side}.stats.txt").read_text().splitlines()
        for line in stats:
            name, _, value = line.partition(": ")
            if name.startswith("cluster.") and "|8091||" in name and name.endswith(".upstream_rq_retry"):
                retries += int(value)
            if name == "listener.127.0.0.1_15006.ssl.handshake":
                handshakes += int(value)
    if not handshakes:
        raise RuntimeError(f"No mTLS handshakes recorded at B. See {run}")
    row = dict(block=block, path=path, target_rps=load["target_rps"],
                achieved_rps=load["achieved_rps"], ok=load["ok_requests"], errors=load["err_requests"],
                p50_ms=load["latency"]["p50_ms"], p99_ms=load["latency"]["p99_ms"],
                scheduled_p99_ms=scheduled["latency"]["p99_ms"],
                planned=scheduled["planned_requests"], scheduled_ok=scheduled["ok_requests"],
                scheduled_errors=scheduled["err_requests"],
                a1_p99_ms=callers[0]["p99_ms"], a2_p99_ms=callers[1]["p99_ms"],
                a1_cores=data["cpu_vcores"]["envoy_client"]["total"],
                a2_cores=data["cpu_vcores"]["envoy_client2"]["total"],
                b_cores=data["cpu_vcores"]["envoy_server"]["total"],
                a1_throttled_pct=throttle_pct(run, "client"), a2_throttled_pct=throttle_pct(run, "client2"),
                b_throttled_pct=throttle_pct(run, "server"), retries=retries, mtls_handshakes=handshakes)
    scheduler = data.get("scheduler", {})
    for role, label in (("client", "a1"), ("client2", "a2"), ("server", "b")):
        proxy = scheduler.get("proxies", {}).get(role, {})
        for field in ("peak_worker_cpu_pct", "peak_worker_wait_pct", "peak_cgroup_psi_pct", "psi_scope", "throttled_periods", "cpu_weight"):
            row[f"{label}_{field}"] = proxy.get(field)
    for field in ("peak_host_psi_pct", "peak_per_cpu_steal_pct"):
        row[field] = scheduler.get(field)
    return row


def write_summary(out, rows):
    with (out / "measurements.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    lines = [
        "# Two callers, one backend",
        "",
        "Median of run-level measurements. Each run pools RPC observations from both callers. "
        "RPC p99 starts at the gRPC call. Scheduled p99 includes waiting to issue a successful call. "
        "Goodput counts successful calls started during the measurement window per second. "
        "The CSV also records the number of planned arrivals that completed successfully.",
        "",
        "| Outbound → inbound | Runs | Goodput (RPC/s) | Errors (sum) | RPC p50 (ms) | RPC p99 (ms) | Scheduled p99 (ms) |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for path in sorted({r["path"] for r in rows}):
        group = [r for r in rows if r["path"] == path]
        fields = [median(r[k] for r in group) for k in ("achieved_rps", "p50_ms", "p99_ms", "scheduled_p99_ms")]
        lines.append(f"| {path} | {len(group)} | {fields[0]:,.0f} | {sum(r['errors'] for r in group)} | "
                     f"{fields[1]:.3f} | {fields[2]:.3f} | {fields[3]:.3f} |")
    (out / "summary.md").write_text("\n".join(lines) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--out-dir", type=Path)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    defaults = dict(TARGET_RPS="8500", CONNECTIONS="20", MAX_IN_FLIGHT="32", APP_DELAY_US="1200",
                    CLIENT_CONCURRENCY="4", SERVER_CONCURRENCY="8", PAYLOAD_BYTES="2048",
                    WARMUP_SECS="5", DURATION_SECS="20", STDOUT_SINK="file",
                    ENABLE_SCHED_METRICS="1", ISOLATE_PROXY_CGROUPS="0")
    env = {**defaults, **os.environ, "CALLERS": "2"}
    if int(env["TARGET_RPS"]) <= 0:
        parser.error("set TARGET_RPS to a positive fixed arrival rate")
    if args.out_dir:
        out = args.out_dir.resolve()
        out.mkdir(parents=True, exist_ok=False)
    else:
        results = ROOT / "results"
        results.mkdir(exist_ok=True)
        out = Path(tempfile.mkdtemp(prefix="fanin-", dir=results))
    print(out, flush=True)
    subprocess.run(["make", "configs"], cwd=ROOT, check=True)
    binaries = {"x86_64": "envoy-linux-amd64", "aarch64": "envoy-linux-arm64"}
    default_binary = ROOT / "bin" / binaries.get(platform.machine(), "envoy")
    binary = Path(env.get("ENVOY_BIN", default_binary)).resolve()
    env["ENVOY_BIN"] = str(binary)
    settings = list(defaults) + ["CALLERS", "CLIENT_CPU_QUOTA", "SERVER_CPU_QUOTA", "CLIENT_CPU_WEIGHT", "SERVER_CPU_WEIGHT", "CLIENT_ENVOY_CPUS",
                                 "CLIENT2_ENVOY_CPUS", "SERVER_ENVOY_CPUS", "MOCK_CPUS", "LOADGEN_CPUS",
                                 "BURST_PERIOD_MS", "BURST_DUTY_PERCENT", "EXTRA_ENV_COUNT", "ENABLE_PERF"]
    artifacts = [binary]
    artifacts.extend(ROOT / "bench-bin/target/release" / name for name in ("loadgen", "mock_backend", "mock_als"))
    for profile in PROFILES.values():
        configs = ROOT / "configs/generated" / profile
        artifacts.extend([configs / "envoy-client.json", configs / "envoy-server.json"])
    hashes = {}
    for file in artifacts:
        digest = hashlib.sha256()
        with file.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        hashes[str(file)] = digest.hexdigest()
    manifest = dict(settings={k: env.get(k, "") for k in settings}, uname=list(platform.uname()),
                    envoy_version=subprocess.check_output([binary, "--version"], text=True).strip(), sha256=hashes,
                    order=[ORDERS[i % len(ORDERS)] for i in range(args.repeats)])
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    rows = []
    for block, order in enumerate(manifest["order"], 1):
        for path in order:
            a, b = path.split("-")
            run = out / f"block-{block}" / path
            run.mkdir(parents=True)
            print(f"Block {block}  {path}", flush=True)
            with (run / "run.log").open("w") as log:
                subprocess.run([ROOT / "scripts/run-profile.sh", PROFILES[a], PROFILES[b]], cwd=ROOT,
                               env={**env, "OUT_DIR": str(run)}, stdout=log, stderr=subprocess.STDOUT, check=True)
            row = measure(run, block, path)
            rows.append(row)
            write_summary(out, rows)
            print(f"  {row['achieved_rps']:,.0f} RPC/s, {row['errors']} errors, p99 {row['p99_ms']:.2f} ms", flush=True)


if __name__ == "__main__":
    main()

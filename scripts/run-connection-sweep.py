#!/usr/bin/env python3
"""Test HTTP/2 pool sharing and inbound worker placement with two L7 mTLS callers."""

import argparse
import csv
import json
import math
import os
import platform
import re
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parents[1]
PROFILE = "05-l7-prod-full"
# A worker count, one upstream pool per caller channel, exact balancing on B.
CASES = [(4, False, False), (4, True, False), (4, False, True), (4, True, True),
         (1, False, True), (1, True, True)]
AFFINITY = dict(SERVER_ENVOY_CPUS="0-7", CLIENT_ENVOY_CPUS="8-9,24-25",
                CLIENT2_ENVOY_CPUS="10-11,26-27", LOADGEN_CPUS="12-13,28-29", MOCK_CPUS="14-15,30-31")
LIVE_FILTER = (r"downstream_cx_http2_(active|total)$|15006\.worker_\d+\.downstream_cx_active$|"
               r"worker_\d+\.dispatcher\.(loop_duration_us|poll_delay_us)$|15006\.ssl\.handshake$")


def write_configs(run, dedicated, balanced, rate_sweep=False):
    base = ROOT / "configs/generated" / PROFILE
    client = json.loads((base / "envoy-client.json").read_text())
    cluster = next(c for c in client["static_resources"]["clusters"] if c["name"].startswith("outbound|8091|"))
    cluster["connection_pool_per_downstream_connection"] = dedicated
    server = json.loads((base / "envoy-server.json").read_text())
    if balanced:
        server["static_resources"]["listeners"][0]["connection_balance_config"] = {"exact_balance": {}}
    server["enable_dispatcher_stats"] = True
    server["stats_flush_interval"] = "1s"
    for side, cfg in (("client", client), ("server", server)):
        if rate_sweep:
            listener = cfg["static_resources"]["listeners"][0]
            if side == "client":
                listener["connection_balance_config"] = {"exact_balance": {}}
            hcm = listener["filter_chains"][0]["filters"][0]["typed_config"]
            hcm["access_log"].append({
                "name": "envoy.access_loggers.file",
                "filter": {"header_filter": {"header": {"name": "x-request-id", "string_match": {"suffix": "0"}}}},
                "typed_config": {
                    "@type": "type.googleapis.com/envoy.extensions.access_loggers.file.v3.FileAccessLog",
                    "path": str(run / f"{side}-rpc-times.csv"),
                    "log_format": {"text_format_source": {"inline_string":
                        "%REQ(X-REQUEST-ID)%,%START_TIME(%s%6f)%,%COMMON_DURATION(DS_RX_BEG:DS_TX_END:us)%,"
                        "%UPSTREAM_REQUEST_ATTEMPT_COUNT%,%GRPC_STATUS_NUMBER%,%RESPONSE_CODE%\n"}},
                },
            })
        (run / f"{side}.json").write_text(json.dumps(cfg, indent=2) + "\n")
        if rate_sweep and side == "client":
            hcm["access_log"][-1]["typed_config"]["path"] = str(run / "client2-rpc-times.csv")
            (run / "client2-template.json").write_text(json.dumps(cfg, indent=2) + "\n")


def live_stats():
    url = "http://127.0.0.1:15000/stats?" + urllib.parse.urlencode({"filter": LIVE_FILTER})
    with urllib.request.urlopen(url, timeout=2) as response:
        stats = dict(line.split(": ", 1) for line in response.read().decode().splitlines() if ": " in line)
    placement = [int(stats[f"listener.127.0.0.1_15006.worker_{i}.downstream_cx_active"]) for i in range(8)]
    h2 = int(stats["http.inbound_grpc.downstream_cx_http2_active"])
    if h2 == 0 or sum(placement) != h2:
        raise ValueError(f"Inconsistent inbound connection sample: HTTP/2={h2}, placement={placement}")
    row = dict(time_ns=time.time_ns(), connections=placement, h2_total=int(stats["http.inbound_grpc.downstream_cx_http2_total"]),
               handshakes=int(stats["listener.127.0.0.1_15006.ssl.handshake"]))
    for name in ("loop_duration_us", "poll_delay_us"):
        values = []
        for i in range(8):
            value = stats.get(f"listener_manager.worker_{i}.dispatcher.{name}", "")
            match = re.search(r"\bP99\(([^,]+),", value)
            p99 = float(match[1]) if match else math.nan
            values.append(p99 if math.isfinite(p99) else None)
        row[name] = values
    return row


def run_case(run, env, dedicated, balanced, wanted=None, rate_sweep=False):
    write_configs(run, dedicated, balanced, rate_sweep)
    cfg = dict(env, CLIENT_CONFIG=str(run / "client.json"), SERVER_CONFIG=str(run / "server.json"), OUT_DIR=str(run))
    if rate_sweep:
        cfg["CLIENT2_CONFIG"] = str(run / "client2-template.json")
    with (run / "run.log").open("w") as log, subprocess.Popen(
        [ROOT / "scripts/run-profile.sh", PROFILE], cwd=ROOT, env=cfg, stdout=log, stderr=subprocess.STDOUT
    ) as process:
        marker = run / "measurement-start.ns"
        while not marker.exists() or not marker.stat().st_size:
            if process.poll() is not None:
                raise RuntimeError(f"Benchmark stopped before measurement. See {run}/run.log")
            time.sleep(.05)
        start = int(marker.read_text()) / 1e9
        if wanted is not None:
            # Classify during warmup, before observing the latency outcome.
            time.sleep(max(0, start - 2 - time.time()))
            early = live_stats()
            (run / "warmup.json").write_text(json.dumps(early) + "\n")
            if sum(early["connections"]) != 2:
                raise ValueError(f"Expected two established H2 connections in {run}")
            occupied = sum(n > 0 for n in early["connections"])
            if occupied not in wanted:
                process.terminate()
                process.wait()
                if env.get("KEEP_STDOUT_LOGS") != "1":
                    for access_log in run.glob("envoy-*.stdout.log"):
                        access_log.write_bytes(b"")
                return False
        with (run / "inbound.jsonl").open("w") as samples:
            for offset in range(1, int(env["DURATION_SECS"])):
                time.sleep(max(0, start + offset + .25 - time.time()))
                samples.write(json.dumps(live_stats()) + "\n")
        if process.wait():
            raise RuntimeError(f"Benchmark failed. See {run}/run.log")
    return True


def measure(run, expected_client_weight=100, expected_server_weight=100):
    result = json.loads((run / "result.json").read_text())
    load = result["loadgen"]
    scheduled = load["scheduled"]
    interval_p99 = [s["p99_ms"] for s in load["latency_intervals"] if s["p99_ms"] is not None]
    samples = [json.loads(s) for s in (run / "inbound.jsonl").read_text().splitlines()]
    sched = [json.loads(s) for s in (run / "scheduler.jsonl").read_text().splitlines()]
    totals = defaultdict(float)
    waits = defaultdict(float)
    for interval in sched:
        for role, workers in interval["workers"].items():
            for w in workers:
                i = int(w["name"].split("_")[-1])
                totals[role, i] += w["cpu_pct"] * interval["elapsed_ns"]
                waits[role, i] += w["runqueue_wait_ms"]
    elapsed = sum(s["elapsed_ns"] for s in sched)
    hot = max(range(8), key=lambda i: totals["server", i])
    loop = [s["loop_duration_us"][hot] for s in samples if s["loop_duration_us"][hot] is not None]
    poll = [s["poll_delay_us"][hot] for s in samples if s["poll_delay_us"][hot] is not None]
    placement = [s["connections"] for s in samples]
    start_ns = int((run / "measurement-start.ns").read_text())
    stop_ns = start_ns + round(load["duration_secs"] * 1e9)
    with (run / "handler-samples.csv").open() as f:
        durations = sorted(int(s["duration_us"]) for s in csv.DictReader(f) if start_ns <= int(s["start_unix_ns"]) < stop_ns)
    proxies = result["scheduler"]["proxies"]
    if len(load["callers"]) != 2 or not all(c["ok_requests"] for c in load["callers"]):
        raise ValueError("Both callers must complete requests")
    expected_weights = {"server": expected_server_weight, "client": expected_client_weight, "client2": expected_client_weight}
    if not all(p["cpu_weight"] == expected_weights[role] and p["cpu_max"].split()[0] == "max"
               for role, p in proxies.items()):
        raise ValueError(f"Unexpected CPU quota or weight: {proxies}")
    retries = 0
    retry_overflow = 0
    outbound_overflow = 0
    inbound_overflow = None
    for side in ("server", "client", "client2"):
        for line in (run / f"envoy-{side}.stats.txt").read_text().splitlines():
            if re.match(r"cluster\.(inbound|outbound)\|8091\|.*\.upstream_rq_retry:", line):
                retries += int(line.split(": ")[1])
            if re.match(r"cluster\.(inbound|outbound)\|8091\|.*\.upstream_rq_retry_overflow:", line):
                retry_overflow += int(line.split(": ")[1])
            if side != "server" and re.match(r"cluster\.outbound\|8091\|.*\.upstream_rq_active_overflow:", line):
                outbound_overflow += int(line.split(": ")[1])
            if side == "server" and line.startswith("cluster.inbound|8091||.upstream_rq_active_overflow: "):
                inbound_overflow = int(line.split(": ")[1])
    return dict(b_h2_min=min(map(sum, placement)), b_h2_max=max(map(sum, placement)),
                b_tls_handshakes=samples[-1]["handshakes"], b_h2_total=samples[-1]["h2_total"],
                b_workers_min=min(sum(n > 0 for n in p) for p in placement),
                b_workers_max=max(sum(n > 0 for n in p) for p in placement),
                b_peak_connections_per_worker=max(map(max, placement)),
                b_worker_connections="/".join(map(str, placement[len(placement)//2])),
                achieved_rps=round(load["achieved_rps"], 2), errors=load["err_requests"], planned=scheduled["planned_requests"],
                scheduled_ok=scheduled["ok_requests"], scheduled_errors=scheduled["err_requests"],
                rpc_p99_ms=load["latency"]["p99_ms"], scheduled_p99_ms=scheduled["latency"]["p99_ms"],
                peak_interval_p99_ms=max(interval_p99), intervals_ge_100ms=sum(x >= 100 for x in interval_p99),
                handler_p99_ms=durations[math.ceil(.99 * len(durations))-1]/1000, handler_samples=len(durations),
                b_cores=result["cpu_vcores"]["envoy_server"]["total"], b_hot_worker=hot,
                b_hot_cpu_pct=round(totals["server", hot]/elapsed, 2),
                b_hot_runqueue_pct=round(waits["server", hot]*1e8/elapsed, 3),
                b_hot_loop_p99_us=round(median(loop), 2), b_hot_poll_p99_us=round(median(poll), 2) if poll else None,
                a_hot_cpu_pct=round(max(v for (role, _), v in totals.items() if role != "server")/elapsed, 2),
                b_psi_pct=round(sum(s["cpu_psi_some_pct"]["server"]*s["elapsed_ns"] for s in sched)/elapsed, 3),
                lifetime_service_retries=retries, lifetime_retry_overflow=retry_overflow,
                lifetime_a_active_overflow=outbound_overflow, lifetime_b_active_overflow=inbound_overflow,
                throttled_periods=sum(p["throttled_periods"] for p in proxies.values()))


def measure_rpc_times(run):
    # A retry can produce several inbound records for one outbound stream.
    # Only compare pairs with exactly one record and a successful first attempt on each side.
    streams = {}
    malformed = 0
    for side in ("client", "server"):
        records = {}
        files = [run / f"{side}-rpc-times.csv"]
        if side == "client" and (run / "client2-template.json").exists():
            files.append(run / "client2-rpc-times.csv")
        for path in files:
            with path.open() as f:
                for fields in csv.reader(f):
                    if len(fields) != 6:
                        malformed += 1
                        continue
                    request_id, start, duration, attempts, grpc, http = fields
                    if request_id in records or (attempts, grpc, http) != ("1", "0", "200") or duration == "-":
                        records[request_id] = None
                    else:
                        records[request_id] = (int(start), int(duration))
        streams[side] = records
    begin = int((run / "measurement-start.ns").read_text()) // 1000
    load = json.loads((run / "loadgen.json").read_text())
    end = begin + round(load["duration_secs"] * 1e6)
    joined = []
    eligible = 0
    for request_id, a in streams["client"].items():
        if a is None or not begin <= a[0] < end:
            continue
        eligible += 1
        b = streams["server"].get(request_id)
        if b is not None:
            pre = b[0] - a[0]
            joined.append((a[1], b[1], pre, a[1] - b[1] - pre))
    if not joined:
        raise ValueError(f"No matching single-attempt successful RPCs in {run}")
    joined.sort()
    rank = math.ceil(.99 * len(joined)) - 1
    tail = joined[rank:]
    return dict(timing_eligible=eligible, timing_pairs=len(joined), timing_malformed_lines=malformed,
                timing_pairs_negative_segment=sum(pre < 0 or post < 0 for _, _, pre, post in joined),
                paired_a_p99_ms=joined[rank][0]/1000, paired_b_p99_ms=sorted(x[1] for x in joined)[rank]/1000,
                **{name: round(sum(x[i] for x in tail)/(len(tail)*1000), 3) for i, name in enumerate(
                    ("a_tail_mean_ms", "a_tail_inside_b_ms", "a_tail_before_b_ms", "a_tail_after_b_ms"))})


def measure_rate(run):
    data = json.loads((run / "result.json").read_text())
    workers = data["scheduler"]["proxies"]
    cpu = data["cpu_vcores"]
    return dict(b_peak_worker_cpu_pct=workers["server"]["peak_worker_cpu_pct"],
                a_peak_worker_cpu_pct=max(workers[side]["peak_worker_cpu_pct"] for side in ("client", "client2")),
                a1_cores=cpu["envoy_client"]["total"], a2_cores=cpu["envoy_client2"]["total"],
                generator_cores=cpu["loadgen"]["total"], backend_cores=cpu["mock_backend"]["total"],
                host_peak_psi_pct=data["scheduler"]["peak_host_psi_pct"], **measure_rpc_times(run))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--cpu-weight", type=int, default=100,
                        help="cgroup v2 CPU weight for all three proxies (default: 100)")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--two-connection-placement", action="store_true",
                        help="Measure the first N natural placements on one B worker and on two B workers")
    modes.add_argument("--rate-sweep", action="store_true",
                       help="Test 14k to 75k offered RPC/s with 21 inbound HTTP/2 connections")
    modes.add_argument("--smt-pair-cpus", metavar="CPUS",
                       help="At 75k RPC/s, alternate B's usual CPU set with this set of sibling pairs")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    settings = dict(CALLERS="2", SERVER_CONCURRENCY="8", TARGET_RPS="25000", CONNECTIONS="20", MAX_IN_FLIGHT="32",
                    PAYLOAD_BYTES="2048", APP_DELAY_US="1200", WARMUP_SECS="5", DURATION_SECS="15",
                    CLIENT_CPU_QUOTA="", SERVER_CPU_QUOTA="",
                    CLIENT_CPU_WEIGHT=str(args.cpu_weight), SERVER_CPU_WEIGHT=str(args.cpu_weight),
                    ENABLE_SCHED_METRICS="1", SAMPLE_HANDLER_TIMING="1", ENABLE_PERF="0",
                    BURST_PERIOD_MS="0", BURST_DUTY_PERCENT="100", EXTRA_ENV_COUNT="0", STDOUT_SINK="file")
    for key, default in AFFINITY.items():
        settings[key] = os.environ.get(key, default)
    binary = Path(os.environ.get("ENVOY_BIN", ROOT / "bin/envoy-istio-1.32.1-linux-amd64")).resolve()
    settings["ENVOY_BIN"] = str(binary)
    (ROOT / "results").mkdir(exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix="connection-sweep-", dir=ROOT / "results"))
    print(out, flush=True)
    # Interleave treatments, reverse the second block and rotate the third.
    order = [0, 5, 2, 1, 4, 3]
    orders = [order, order[::-1], order[3:] + order[:3]]
    test_rate = args.rate_sweep or args.smt_pair_cpus is not None
    if test_rate:
        del settings["TARGET_RPS"], settings["CONNECTIONS"]
        settings.update(TOTAL_CONNECTIONS="21", MAX_IN_FLIGHT="128", APP_DELAY_US="0")
    else:
        settings["TOTAL_CONNECTIONS"] = ""
    if args.smt_pair_cpus:
        pair = [settings["SERVER_ENVOY_CPUS"], args.smt_pair_cpus]
        plan = [[(75000, True, cpus) for cpus in (pair if b % 2 == 0 else pair[::-1])] for b in range(args.repeats)]
    elif args.rate_sweep:
        # Hold worker occupancy at 2–3 connections in the exact-placement arm.
        # The default-placement arm measures what the kernel actually assigned.
        rates = [(30000, True), (75000, False), (60000, True), (14000, True),
                 (30000, False), (75000, True), (60000, False)]
        rate_orders = [rates, rates[::-1], rates[3:] + rates[:3]]
        plan = [rate_orders[b % len(rate_orders)] for b in range(args.repeats)]
    elif args.two_connection_placement:
        # A fresh pair of TCP connections gets a fresh reuseport assignment.
        # Limit draws explicitly and report if the requested sample is incomplete.
        plan = [[(1, False, False)] for _ in range(24 * args.repeats)]
    else:
        plan = [[CASES[i] for i in orders[b % len(orders)]] for b in range(args.repeats)]
    manifest = dict(kernel=platform.release(), envoy_version=subprocess.check_output([binary, "--version"], text=True).strip(),
                    settings=settings, orders=plan, two_connection_placement=args.two_connection_placement,
                    repeats=args.repeats, rate_sweep=args.rate_sweep, smt_pair_cpus=args.smt_pair_cpus)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    with (out / "measurements.csv").open("w", newline="") as f:
        writer = None
        counts = {1: 0, 2: 0}
        for block, cases in enumerate(manifest["orders"], 1):
            for case in cases:
                cpus = settings["SERVER_ENVOY_CPUS"]
                if test_rate:
                    rate, balanced = case[:2]
                    if args.smt_pair_cpus:
                        cpus = case[2]
                    a_workers, dedicated = 4, True
                else:
                    a_workers, dedicated, balanced = case
                    rate = int(settings["TARGET_RPS"])
                pool = "per-channel" if dedicated else "shared"
                placement = "exact" if balanced else "default"
                run = out / f"b{block}-a{a_workers}-{pool}-{placement}"
                if test_rate:
                    run = out / f"b{block}-r{rate}-{placement}"
                    if args.smt_pair_cpus:
                        run = out / f"{run.name}-cpu{cpus}"
                run.mkdir()
                env = {**os.environ, **settings, "CLIENT_CONCURRENCY": str(a_workers), "TARGET_RPS": str(rate),
                       "SERVER_ENVOY_CPUS": cpus}
                wanted = {k for k, v in counts.items() if v < args.repeats} if args.two_connection_placement else None
                if not run_case(run, env, dedicated, balanced, wanted, test_rate):
                    print(f"{run.name}: skipped after warmup placement check", flush=True)
                    continue
                row = dict(block=block, a_workers=a_workers, pool=pool, placement=placement,
                           **measure(run, args.cpu_weight, args.cpu_weight))
                if test_rate:
                    if (row["b_h2_min"], row["b_h2_max"], row["b_tls_handshakes"], row["b_h2_total"]) != (21, 21, 21, 21):
                        raise ValueError(f"Expected 21 persistent mTLS HTTP/2 connections at B. See {run}")
                    row["target_rps"] = rate
                    row["b_cpus"] = cpus
                    row.update(measure_rate(run))
                if writer is None:
                    writer = csv.DictWriter(f, fieldnames=row, lineterminator="\n")
                    writer.writeheader()
                writer.writerow(row)
                f.flush()
                print(f"{run.name}: B {row['b_h2_min']}–{row['b_h2_max']} connections, "
                      f"{row['b_workers_min']} workers, {row['achieved_rps']:.0f} RPC/s, "
                      f"p99 {row['rpc_p99_ms']:.1f} ms", flush=True)
                if args.two_connection_placement:
                    early = json.loads((run / "warmup.json").read_text())
                    occupied = sum(n > 0 for n in early["connections"])
                    if (row["b_workers_min"], row["b_workers_max"]) != (occupied, occupied):
                        raise ValueError(f"Worker placement changed during measurement in {run}")
                    counts[occupied] += 1
                    if min(counts.values()) == args.repeats:
                        return
    if args.two_connection_placement:
        raise RuntimeError(f"Finished draw limit with {counts} qualifying measurements")


if __name__ == "__main__":
    main()

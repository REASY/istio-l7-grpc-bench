#!/usr/bin/env python3
"""Test inbound Envoy CPU weights with and without a runnable sibling on the same CPUs."""

import argparse
import csv
import json
import os
import platform
import random
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CG = Path("/sys/fs/cgroup")


def counter(group, name):
    return int(dict(line.split() for line in (group / "cpu.stat").read_text().splitlines())[name])


def group_of(pid):
    lines = Path(f"/proc/{pid}/cgroup").read_text().splitlines()
    return CG / next(line[3:].lstrip("/") for line in lines if line.startswith("0::"))


def server_group(bench_pid):
    for child in Path(f"/proc/{bench_pid}/task/{bench_pid}/children").read_text().split():
        proc = Path("/proc", child)
        try:
            args = (proc / "cmdline").read_bytes().split(b"\0")
            if b"--base-id" in args and args[args.index(b"--base-id") + 1] == b"1":
                return group_of(child)
        except FileNotFoundError:
            continue
    raise RuntimeError("Could not identify the live inbound proxy")


def check_group(group, weight):
    if int((group / "cpu.weight").read_text()) != weight:
        raise RuntimeError(f"Unexpected kernel CPU weight for {group}")
    for parent in [group, *group.parents]:
        if parent == CG:
            break
        if (parent / "cpu.max").read_text().split()[0] != "max":
            raise RuntimeError(f"CPU quota on {parent} would confound the weight experiment")
        if (parent / "cpu.idle").exists() and (parent / "cpu.idle").read_text().strip() == "1":
            raise RuntimeError(f"Idle scheduling on {parent} would confound the weight experiment")


def cpu_snapshot(cpus, server, neighbor):
    busy = 0
    for line in Path("/proc/stat").read_text().splitlines():
        name, *fields = line.split()
        if name.startswith("cpu") and name[3:].isdigit() and int(name[3:]) in cpus:
            busy += sum(int(fields[col]) for col in (0, 1, 2, 5, 6))
    return time.monotonic(), busy / os.sysconf("SC_CLK_TCK"), counter(server, "usage_usec") / 1e6, (
        counter(neighbor, "usage_usec") / 1e6 if neighbor else 0)


def run_case(out, env, cpus, block, weight, loaded, profile, neighbor_weight, on_ms):
    layer = "L4" if profile == "00-l4-tcp" else "L7"
    run = out / f"b{block}-{layer}-w{weight}-{'on' if loaded else 'off'}"
    run.mkdir()
    unit = f"bench-neighbor-{os.getpid()}-{run.name}.scope"
    burner = None
    with (run / "run.log").open("w") as log:
        try:
            if loaded:
                # One process per selected CPU, all in the same competing cgroup.
                burner = subprocess.Popen([
                    "systemd-run", "--user", "--scope", "--quiet", "--unit", unit,
                    "-p", f"CPUWeight={neighbor_weight}", "-p", "RuntimeMaxSec=120s", sys.executable,
                    __file__, "--neighbor-on-ms", str(on_ms), "--burn", *map(str, cpus)], stdout=log, stderr=log)
            with subprocess.Popen(
                [ROOT / "scripts/run-profile.sh", profile],
                cwd=ROOT, stdout=log, stderr=log, env=dict(env, OUT_DIR=str(run), SERVER_CPU_WEIGHT=str(weight)),
            ) as bench:
                marker = run / "measurement-start.ns"
                while not marker.exists() or not marker.stat().st_size:
                    if bench.poll() is not None:
                        raise RuntimeError(f"Benchmark stopped before measurement. See {run}/run.log")
                    time.sleep(.05)
                start = int(marker.read_text()) / 1e9
                server = server_group(bench.pid)
                check_group(server, weight)
                neighbor = None
                if burner:
                    neighbor = group_of(burner.pid)
                    check_group(neighbor, neighbor_weight)
                    if neighbor.parent != server.parent or neighbor == server:
                        raise RuntimeError("Server and competitor must be sibling cgroups")
                # Read both cgroups inside the measurement window, before teardown.
                time.sleep(max(0, start + .5 - time.time()))
                before = cpu_snapshot(cpus, server, neighbor)
                time.sleep(max(0, start + int(env["DURATION_SECS"]) - .5 - time.time()))
                after = cpu_snapshot(cpus, server, neighbor)
                if burner and burner.poll() is not None:
                    raise RuntimeError(f"Competitor exited early. See {run}/run.log")
                if bench.wait() != 0:
                    raise RuntimeError(f"Benchmark failed. See {run}/run.log")
        finally:
            if burner:
                if burner.poll() is None:
                    subprocess.run(["systemctl", "--user", "stop", unit], check=True)
                burner.wait()
    dt = after[0] - before[0]
    busy, b_cpu, peer_cpu = [(a - b) / dt for a, b in zip(after[1:], before[1:])]
    data = json.loads((run / "result.json").read_text())
    load = data["loadgen"]
    sched = load["scheduled"]
    metrics = data["scheduler"]
    b = metrics["proxies"]["server"]
    if sorted(cpus) != b["allowed_cpus"]:
        raise RuntimeError("Inbound proxy and neighbor CPU sets differ")
    for role, proxy in metrics["proxies"].items():
        expected = weight if role == "server" else 100
        if proxy["cpu_weight"] != expected or not proxy["cpu_max"].startswith("max "):
            raise RuntimeError(f"Unexpected CPU settings for {role}")
    return dict(block=block, layer=layer, neighbor=int(loaded), b_weight=weight,
                neighbor_weight=neighbor_weight if loaded else "", neighbor_on_ms=on_ms if loaded else 0,
                rpc_p99_ms=load["latency"]["p99_ms"], scheduled_p99_ms=sched["latency"]["p99_ms"],
                achieved_rps=round(load["achieved_rps"], 2), errors=load["err_requests"],
                planned=sched["planned_requests"], scheduled_ok=sched["ok_requests"], scheduled_errors=sched["err_requests"],
                b_cpu=round(b_cpu, 3), neighbor_cpu=round(peer_cpu, 3),
                other_cpu_on_b_set=round(busy-b_cpu-peer_cpu, 3), cpu_sample_s=round(dt, 3),
                b_worker_peak_wait_pct=b["peak_worker_wait_pct"], b_peak_psi_pct=b["peak_cgroup_psi_pct"],
                throttled_periods=sum(p["throttled_periods"] for p in metrics["proxies"].values()),
                peak_cpu_steal_pct=metrics["peak_per_cpu_steal_pct"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--compare-protocols-at", type=int, metavar="WEIGHT",
                        help="Compare L4 and full L7 at this weight, plus a full-L7 weight-100 reference, with the competitor active")
    parser.add_argument("--neighbor-weight", type=int, default=100, help="Weight of the competing cgroup")
    parser.add_argument("--neighbor-on-ms", type=int, default=1000,
                        help="Milliseconds the competitor is runnable in each one-second period (default: 1000)")
    parser.add_argument("--burn", nargs="+", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--burn-one", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not 1 <= args.neighbor_on_ms <= 1000 or not 1 <= args.neighbor_weight <= 10000:
        parser.error("Use 1–1000 runnable ms per second and a neighbor weight in 1–10000")
    if args.burn_one:
        if args.neighbor_on_ms == 1000:
            while True:
                pass
        while True:
            now = time.monotonic_ns()
            cycle = now - now % 1_000_000_000
            # A shared monotonic phase synchronizes workers without a coordinator.
            while time.monotonic_ns() < cycle + args.neighbor_on_ms * 1_000_000:
                pass
            time.sleep(max(0, cycle + 1_000_000_000 - time.monotonic_ns()) / 1e9)
    if args.burn:
        workers = [subprocess.Popen(["taskset", "-c", str(cpu), sys.executable, __file__, "--burn-one",
                                     "--neighbor-on-ms", str(args.neighbor_on_ms)]) for cpu in args.burn]
        for worker in workers:
            worker.wait()
        return
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    if args.compare_protocols_at is not None and not 1 <= args.compare_protocols_at <= 10000:
        parser.error("The cgroup v2 weight range is 1–10000")
    # On the 9950X the inbound proxy and neighbor share one thread per physical
    # core. The benchmark assigns no other processes to their SMT siblings.
    cpus = [int(cpu) for cpu in os.environ.get("WEIGHT_TEST_CPUS", "0,1,2,3").split(",")]
    if len(cpus) != len(set(cpus)) or not set(cpus) <= os.sched_getaffinity(0):
        parser.error("WEIGHT_TEST_CPUS must list distinct available logical CPUs")
    env = dict(os.environ, SERVER_ENVOY_CPUS=",".join(map(str, cpus)), CALLERS="2", CLIENT_CPU_QUOTA="",
               SERVER_CPU_QUOTA="", CLIENT_CPU_WEIGHT="100", ISOLATE_PROXY_CGROUPS="1", ENABLE_SCHED_METRICS="1",
               ENABLE_PERF="0", BURST_PERIOD_MS="0", BURST_DUTY_PERCENT="100", STDOUT_SINK="file", EXTRA_ENV_COUNT="0")
    for key, value in dict(TARGET_RPS="8500", MAX_IN_FLIGHT="32", CONNECTIONS="20", PAYLOAD_BYTES="2048", APP_DELAY_US="1200",
                    WARMUP_SECS="3", DURATION_SECS="12", CLIENT_CONCURRENCY="4", SERVER_CONCURRENCY="8",
                    CLIENT_ENVOY_CPUS="8-9,24-25", CLIENT2_ENVOY_CPUS="10-11,26-27", LOADGEN_CPUS="12-13,28-29",
                    MOCK_CPUS="14-15,30-31").items():
        env.setdefault(key, value)
    if int(env["DURATION_SECS"]) < 3 or int(env["WARMUP_SECS"]) + int(env["DURATION_SECS"]) > 100:
        parser.error("Use at least 3 measured seconds and at most 100 seconds total per trial")
    (ROOT / "results").mkdir(exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix="cpu-weight-", dir=ROOT / "results"))
    print(out, flush=True)
    if args.compare_protocols_at is None:
        cases = [(weight, loaded, "05-l7-prod-full") for weight in (4, 17, 100) for loaded in (False, True)]
    else:
        cases = [(args.compare_protocols_at, True, profile) for profile in ("00-l4-tcp", "05-l7-prod-full")]
        if args.compare_protocols_at != 100:
            cases.append((100, True, "05-l7-prod-full"))
    random.Random(7901).shuffle(cases)
    orders = [cases if i % 2 == 0 else cases[::-1] for i in range(args.repeats)]
    if len(cases) == 6 and len(orders) >= 3:
        orders[2] = cases[3:] + cases[:3]
    settings = ("ENVOY_BIN", "TARGET_RPS", "CONNECTIONS", "PAYLOAD_BYTES", "MAX_IN_FLIGHT",
                "APP_DELAY_US", "DURATION_SECS", "WARMUP_SECS", "CLIENT_CONCURRENCY", "SERVER_CONCURRENCY",
                "CLIENT_ENVOY_CPUS", "CLIENT2_ENVOY_CPUS", "LOADGEN_CPUS", "MOCK_CPUS",
                "SERVER_ENVOY_CPUS", "CLIENT_CPU_WEIGHT")
    manifest = dict(kernel=platform.release(), cpus=cpus, orders=orders, neighbor_weight=args.neighbor_weight,
                    neighbor_on_ms=args.neighbor_on_ms,
                    settings={key: env[key] for key in settings if key in env})
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    with (out / "measurements.csv").open("w", newline="") as f:
        writer = None
        for block, order in enumerate(orders, 1):
            for weight, loaded, profile in order:
                row = run_case(out, env, cpus, block, weight, loaded, profile,
                               args.neighbor_weight, args.neighbor_on_ms)
                if writer is None:
                    writer = csv.DictWriter(f, row.keys(), lineterminator="\n")
                    writer.writeheader()
                writer.writerow(row)
                f.flush()
                print(f"Block {block} {row['layer']} weight={weight} neighbor={loaded} p99={row['rpc_p99_ms']:.2f} ms"
                      f" goodput={row['achieved_rps']:.0f} B={row['b_cpu']:.2f} cores", flush=True)


if __name__ == "__main__":
    main()

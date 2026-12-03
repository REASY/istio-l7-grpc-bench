#!/usr/bin/env python3
"""Sample Linux scheduling counters for Envoy workers during the load generator's timed window."""

import argparse
import json
import os
import re
import time
from pathlib import Path

NS = 1_000_000_000


def read(path):
    try:
        return path.read_text()
    except OSError:
        return ""


def cpu_pressure(path):
    for line in read(path).splitlines():
        if line.startswith("some "):
            return int(dict(pair.split("=") for pair in line.split()[1:])["total"])
    return None


def cgroup_path(pid):
    for line in read(Path(f"/proc/{pid}/cgroup")).splitlines():
        if line.startswith("0::"):
            return Path(line[3:])
    return None


def cgroup_mounts():
    # mountinfo escapes whitespace and backslashes as octal; field four is
    # the root of this mount within the cgroup hierarchy (including bind mounts).
    mounts = []
    for line in read(Path("/proc/self/mountinfo")).splitlines():
        if " - cgroup2 " in line:
            fields = line.split()
            root, mount = (Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), field))
                           for field in fields[3:5])
            mounts.append((root, mount))
    return mounts


def cgroup_directory(group, mounts):
    if ".." in group.parts:
        return None
    for root, mount in mounts:
        if group.is_relative_to(root):
            directory = mount / group.relative_to(root)
            if (directory / "cgroup.procs").exists():
                return directory
    return None


def cpu_ticks():
    counters = {}
    for line in read(Path("/proc/stat")).splitlines():
        name, *values = line.split()
        if not name.startswith("cpu"):
            break
        if len(values) >= 8:
            # Guest time is already counted in user/nice, beyond the first eight fields.
            counters[name] = (sum(map(int, values[:8])), int(values[7]))
    return counters


def throttled_periods(directories):
    counts = {}
    for scope, directory in directories.items():
        if directory:
            fields = dict(line.split() for line in read(directory / "cpu.stat").splitlines())
            if "nr_throttled" in fields:
                counts[scope] = int(fields["nr_throttled"])
    return counts


def worker_tasks(pid):
    workers = {}
    try:
        tasks = list(Path(f"/proc/{pid}/task").iterdir())
    except OSError:
        return workers
    for task in tasks:
        name = read(task / "comm").strip()
        if not re.fullmatch(r"(?:wrk:)?worker_\d+", name):
            continue
        values = read(task / "schedstat").split()
        # Linux can expose "0 0 0" when scheduler accounting is unavailable.
        counters = tuple(map(int, values)) if values else ()
        workers[(task.name, name)] = counters if len(counters) == 3 and any(counters) else None
    return workers


def snapshot(proxies, pressure_files):
    workers = {side: worker_tasks(pid) for side, pid in proxies.items()}
    psi = {scope: cpu_pressure(path) if path else None for scope, path in pressure_files.items()}
    ticks = cpu_ticks()
    return time.monotonic_ns(), workers, psi, ticks


def percent(delta, total):
    return round(100 * delta / total, 3) if total > 0 and delta >= 0 else None


def update_peak(summary, key, value):
    if value is not None and (summary[key] is None or value > summary[key]):
        summary[key] = value


def interval(previous, current):
    t0, old_workers, old_psi, old_cpu = previous
    t1, workers, psi, cpu = current
    elapsed = t1 - t0
    pressure = {}
    for scope, value in psi.items():
        before = old_psi[scope]
        pressure[scope] = percent((value - before) * 1000, elapsed) if None not in (value, before) else None
    steal = {}
    for name, (total, stolen) in cpu.items():
        if name in old_cpu:
            old_total, old_stolen = old_cpu[name]
            steal[name] = percent(stolen - old_stolen, total - old_total)
    threads = {}
    for side, tasks in workers.items():
        threads[side] = []
        for (tid, name), after in tasks.items():
            before = old_workers[side].get((tid, name))
            runtime = wait = wait_ms = None
            if before and after:
                runtime = percent(after[0] - before[0], elapsed)
                wait_ns = after[1] - before[1]
                if wait_ns >= 0:
                    wait = percent(wait_ns, elapsed)
                    wait_ms = round(wait_ns / 1_000_000, 3)
            threads[side].append(dict(tid=int(tid), name=name, cpu_pct=runtime,
                                      runqueue_wait_pct=wait, runqueue_wait_ms=wait_ms))
    return dict(elapsed_ns=elapsed, workers=threads, cpu_psi_some_pct=pressure, cpu_steal_pct=steal)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("loadgen_pid", type=int)
    parser.add_argument("duration", type=int)
    parser.add_argument("proxies", nargs="+", help="role=pid")
    args = parser.parse_args()
    proxies = {side: int(pid) for side, pid in (entry.split("=") for entry in args.proxies)}
    mounts = cgroup_mounts()
    runner_group = cgroup_path("self")
    groups = {side: cgroup_path(pid) for side, pid in proxies.items()}
    pressure_files = {"host": Path("/proc/pressure/cpu")}
    directories = {}
    sides = {}
    for side, pid in proxies.items():
        group = groups[side]
        scope = None
        cpu_max = None
        cpu_weight = None
        if group is not None:
            scope = "runner_shared" if group == runner_group else "+".join(k for k, g in groups.items() if g == group)
            directory = cgroup_directory(group, mounts)
            directories[scope] = directory
            pressure_files[scope] = None
            if directory:
                cpu_max = read(directory / "cpu.max").strip() or None
                weight = read(directory / "cpu.weight").strip()
                cpu_weight = int(weight) if weight.isdecimal() else None
                if read(directory / "cgroup.pressure").strip() != "0":
                    pressure_files[scope] = directory / "cpu.pressure"
        sides[side] = dict(pid=pid, allowed_cpus=sorted(os.sched_getaffinity(pid)), psi_scope=scope,
                           cpu_max=cpu_max, cpu_weight=cpu_weight,
                           peak_worker_cpu_pct=None, peak_worker_wait_pct=None, peak_cgroup_psi_pct=None)
    summary = dict(trace="scheduler.jsonl", intervals=0, proxies=sides,
                   peak_host_psi_pct=None, peak_per_cpu_steal_pct=None)
    # The load generator establishes its connections before publishing this timestamp.
    start_file = args.output / "measurement-start.ns"
    while not (stamp := read(start_file).strip()):
        os.kill(args.loadgen_pid, 0)
        time.sleep(0.01)
    start_unix = int(stamp)
    start = time.monotonic_ns() + (start_unix - time.time_ns())
    end = start + args.duration * NS
    time.sleep(max(0, start - time.monotonic_ns()) / NS)
    initial_throttles = throttled_periods(directories)
    previous = snapshot(proxies, pressure_files)
    with (args.output / summary["trace"]).open("w") as trace:
        while previous[0] < end:
            elapsed_seconds = max(0, previous[0] - start) // NS
            deadline = min(end, start + (elapsed_seconds + 1) * NS)
            time.sleep(max(0, deadline - time.monotonic_ns()) / NS)
            current = snapshot(proxies, pressure_files)
            sample = interval(previous, current)
            sample.update(start_unix_ns=start_unix + previous[0] - start, end_unix_ns=start_unix + current[0] - start)
            trace.write(json.dumps(sample) + "\n")
            for side, workers in sample["workers"].items():
                metrics = sides[side]
                for worker in workers:
                    update_peak(metrics, "peak_worker_cpu_pct", worker["cpu_pct"])
                    update_peak(metrics, "peak_worker_wait_pct", worker["runqueue_wait_pct"])
                update_peak(metrics, "peak_cgroup_psi_pct", sample["cpu_psi_some_pct"].get(metrics["psi_scope"]))
            update_peak(summary, "peak_host_psi_pct", sample["cpu_psi_some_pct"]["host"])
            for name, value in sample["cpu_steal_pct"].items():
                if name != "cpu":
                    update_peak(summary, "peak_per_cpu_steal_pct", value)
            summary["intervals"] += 1
            previous = current
    final_throttles = throttled_periods(directories)
    for proxy in sides.values():
        scope = proxy["psi_scope"]
        proxy["throttled_periods"] = None
        if scope in initial_throttles and scope in final_throttles:
            delta = final_throttles[scope] - initial_throttles[scope]
            if delta >= 0:
                proxy["throttled_periods"] = delta
    (args.output / "scheduler-summary.json").write_text(json.dumps(summary, indent=2) + "\n")


if __name__ == "__main__":
    main()

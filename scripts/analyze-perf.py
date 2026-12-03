#!/usr/bin/env python3
"""Aggregate Envoy perf.data self-time and inclusive call stacks by subsystem.

Re-runnable standalone on any existing perf.data or result directory:
  ./scripts/analyze-perf.py results/*-05-l7-prod-full-*/envoy-server.perf.data
  ./scripts/analyze-perf.py results/20261201-110000-05-l7-prod-full-c16-env0
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

SUBSYSTEM_RULES: list[tuple[str, str]] = [
    ("tcmalloc / new / delete", r"tcmalloc|operator new|operator delete|__libc_malloc|cfree|tc_malloc|tc_free"),
    (
        "HTTP/2 + nghttp2 + HeaderMap + HCM/Router",
        r"Http2|nghttp2|HeaderMap|HeaderString|Codec|ConnectionManagerImpl|Router::|StreamDecoder|StreamEncoder|http_connection_manager|Http::Utility",
    ),
    (
        "istio.stats + Envoy::Stats + peer_metadata",
        r"Envoy::Stats|istio|peer_metadata|SymbolTable|StatName|Metric|Histogram|cel::|google::api::expr",
    ),
    ("Lua / LuaJIT + getenv (access-log-metadata)", r"Envoy::Extensions::Filters::(Common|Http)::Lua|\blua[A-Z_]|\blj_|__GI_getenv|\bgetenv\b"),
    ("gRPC ALS + Protobuf (access-log-grpc)", r"AccessLog|accesslog|protobuf|Proto|Grpc::|AsyncClient|HttpGrpc"),
    ("FileAccessLog + Formatter (/dev/stdout)", r"FileAccessLog|Formatter|Substitution|LogFile"),
    ("BoringSSL / TLS / crypto", r"\bssl_|\bSSL_|\bEVP_|aes|gcm|sha256|chacha|bssl|BoringSSL|TransportSockets::Tls"),
    ("Kernel / TCP / nf_tables / libc / vdso", r"\[kernel|\[nf_|libc\.so|\[vdso"),
]

LINE_RE = re.compile(r"^\s*([0-9.]+)%\s+(\S+)\s+\S+\s+(.*)$")
CHILDREN_RE = re.compile(r"^\s*([0-9.]+)%\s+([0-9.]+)%\s+(\S+)\s+\S+\s+(.*)$")


def resolve_perf_data(target: Path) -> Path:
    if target.is_dir():
        cand = target / "envoy-server.perf.data"
        if cand.exists():
            return cand
        raise FileNotFoundError(f"No envoy-server.perf.data inside {target}")
    if not target.exists():
        raise FileNotFoundError(f"perf.data not found: {target}")
    return target


def run_perf_report(perf_data: Path, extra_args: list[str]) -> str:
    cmd = ["perf", "report", "--stdio", "--call-graph", "none", "--sort", "dso,symbol", "-i", str(perf_data), *extra_args]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0 and not proc.stdout.strip():
        raise RuntimeError(f"perf report failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout


def analyze(perf_data: Path) -> tuple[str, dict]:
    self_out = run_perf_report(perf_data, ["--no-children", "--percent-limit", "0.01"])
    children_out = run_perf_report(perf_data, ["--children", "--percent-limit", "1.0"])

    buckets: dict[str, float] = defaultdict(float)
    bucket_top: dict[str, list[dict]] = defaultdict(list)
    top_self: list[dict] = []
    total_self = 0.0

    for line in self_out.splitlines():
        m = LINE_RE.match(line)
        if not m:
            continue
        pct, dso, sym = float(m.group(1)), m.group(2), m.group(3).strip()
        total_self += pct
        if len(top_self) < 25:
            top_self.append({"pct": pct, "dso": dso, "symbol": sym})

        haystack = f"{dso} {sym}"
        matched = "Other Envoy C++ (event loop / absl / std / buffer)"
        for name, pat in SUBSYSTEM_RULES:
            if re.search(pat, haystack, re.I):
                matched = name
                break
        buckets[matched] += pct
        if len(bucket_top[matched]) < 6:
            bucket_top[matched].append({"pct": pct, "dso": dso, "symbol": sym})

    top_children_envoy: list[dict] = []
    for line in children_out.splitlines():
        m = CHILDREN_RE.match(line)
        if not m:
            continue
        ch_pct, self_pct, dso, sym = float(m.group(1)), float(m.group(2)), m.group(3), m.group(4).strip()
        if "envoy" in dso and len(top_children_envoy) < 25:
            top_children_envoy.append({"children_pct": ch_pct, "self_pct": self_pct, "dso": dso, "symbol": sym})

    sorted_buckets = sorted(buckets.items(), key=lambda kv: -kv[1])

    lines: list[str] = [
        f"# Envoy perf Subsystem Breakdown ({perf_data})",
        f"Accounted self-time samples (>=0.01%): {total_self:.2f}%",
        "",
        "## Self-Time by Subsystem",
    ]
    for name, pct in sorted_buckets:
        lines.append(f"{pct:6.2f}%  {name}")
        for item in bucket_top[name]:
            lines.append(f"         {item['pct']:5.2f}%  [{item['dso']}] {item['symbol'][:110]}")

    lines.append("")
    lines.append("## Top 20 Self-Time Symbols (All Workers Aggregated)")
    for item in top_self[:20]:
        lines.append(f"  {item['pct']:5.2f}%  [{item['dso']}] {item['symbol'][:110]}")

    if top_children_envoy:
        lines.append("")
        lines.append("## Top Inclusive Envoy C++ Functions (--children, requires LBR/FP call stacks)")
        for item in top_children_envoy[:20]:
            lines.append(
                f"  {item['children_pct']:5.2f}% (self {item['self_pct']:5.2f}%)  {item['symbol'][:110]}"
            )
    else:
        lines.append("")
        lines.append(
            "## Note: No Envoy userspace inclusive stacks found (binary stripped DWARF; re-run with PERF_CALLGRAPH=lbr on AMD Zen4+/Intel)."
        )

    summary_text = "\n".join(lines) + "\n"
    summary_json = {
        "perf_data": str(perf_data),
        "accounted_self_pct": round(total_self, 2),
        "subsystems": [
            {"name": name, "self_pct": round(pct, 2), "top_symbols": bucket_top[name]}
            for name, pct in sorted_buckets
        ],
        "top_self": top_self,
        "top_children_envoy": top_children_envoy,
    }
    return summary_text, summary_json


def main() -> None:
    parser = argparse.ArgumentParser(description="Aggregate Envoy perf.data by subsystem")
    parser.add_argument("target", type=Path, help="Path to envoy-server.perf.data or a run result directory")
    parser.add_argument("--out-dir", type=Path, default=None, help="Directory to write perf-summary.{txt,json} (defaults to perf.data parent)")
    args = parser.parse_args()

    perf_data = resolve_perf_data(args.target)
    out_dir = args.out_dir or perf_data.parent
    text, data = analyze(perf_data)

    (out_dir / "perf-summary.txt").write_text(text)
    (out_dir / "perf-summary.json").write_text(json.dumps(data, indent=2) + "\n")
    sys.stdout.write(text)


if __name__ == "__main__":
    main()

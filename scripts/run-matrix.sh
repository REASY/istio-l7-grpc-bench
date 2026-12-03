#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
STAMP="$(date +%Y%m%d-%H%M%S)"
RUN_ROOT="${RUN_ROOT:-$ROOT/results/matrix-${STAMP}}"
mkdir -p "$RUN_ROOT"

if [[ "$#" -gt 0 ]]; then
  PROFILES=("$@")
else
  PROFILES=(
    00-l4-tcp
    01-l7-bare
    02-l7-istio-stats
    03-l7-lua-verbatim
    04-l7-grpc-als
    05-l7-prod-full
    06-opt-lua-hoisted
    06b-opt-native-headers
    07-opt-no-als-no-stdout
  )
fi

python3 "$ROOT/configs/render.py"

for p in "${PROFILES[@]}"; do
  echo "=== Running profile: $p ==="
  OUT_DIR="$RUN_ROOT/$p" "$ROOT/scripts/run-profile.sh" "$p"
done

python3 - "$RUN_ROOT" "${PROFILES[@]}" <<'PY'
import json, sys
from pathlib import Path

run_root = Path(sys.argv[1])
profiles = sys.argv[2:]
rows = []
for p in profiles:
    f = run_root / p / "result.json"
    if f.exists():
        rows.append(json.loads(f.read_text()))

(run_root / "summary.json").write_text(json.dumps(rows, indent=2) + "\n")

lines = [
    "# Istio L7 vs L4 gRPC Ablation Matrix",
    "",
    "| Profile | RPS | Errors | Server Envoy vC (u/s) | Client Envoy vC | p50 (ms) | p99 (ms) | Conn p99 Skew (ms) | ALS HTTP Entries | Stdout (MB) |",
    "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
]
for r in rows:
    lg = r["loadgen"]
    lat = lg["latency"]
    srv = r["cpu_vcores"]["envoy_server"]
    cli = r["cpu_vcores"]["envoy_client"]
    als_http = r.get("mock_als", {}).get("http_entries", 0)
    stdout_mb = r.get("server_stdout_bytes", 0) / 1e6
    lines.append(
        f"| `{r['profile']}` | {lg['achieved_rps']:.0f} | {lg['err_requests']} | "
        f"**{srv['total']:.2f}** ({srv['user']:.2f}/{srv['sys']:.2f}) | {cli['total']:.2f} | "
        f"{lat['p50_ms']:.2f} | {lat['p99_ms']:.2f} | "
        f"{lg['per_conn_p99_min_ms']:.2f} - {lg['per_conn_p99_max_ms']:.2f} | "
        f"{als_http} | {stdout_mb:.1f} |"
    )

md = "\n".join(lines) + "\n"
(run_root / "summary.md").write_text(md)
print("\n" + md)
print(f"Saved summary to {run_root / 'summary.md'}")
PY

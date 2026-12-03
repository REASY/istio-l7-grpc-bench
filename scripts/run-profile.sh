#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CLIENT_PROFILE="${1:-05-l7-prod-full}"
SERVER_PROFILE="${2:-$CLIENT_PROFILE}"
PROFILE="$CLIENT_PROFILE"
if [[ "$SERVER_PROFILE" != "$CLIENT_PROFILE" ]]; then
  PROFILE="${CLIENT_PROFILE}--${SERVER_PROFILE}"
fi

TARGET_RPS="${TARGET_RPS:-16000}"
CONNECTIONS="${CONNECTIONS:-39}"
CALLERS="${CALLERS:-1}"
if [[ "$CALLERS" != 1 && "$CALLERS" != 2 ]]; then
  echo "CALLERS must be 1 or 2" >&2
  exit 1
fi
MAX_IN_FLIGHT="${MAX_IN_FLIGHT:-32}"
PAYLOAD_BYTES="${PAYLOAD_BYTES:-2048}"
APP_DELAY_US="${APP_DELAY_US:-0}"
WARMUP_SECS="${WARMUP_SECS:-5}"
DURATION_SECS="${DURATION_SECS:-20}"
SERVER_CONCURRENCY="${SERVER_CONCURRENCY:-16}"
CLIENT_CONCURRENCY="${CLIENT_CONCURRENCY:-4}"
EXTRA_ENV_COUNT="${EXTRA_ENV_COUNT:-0}"
STDOUT_SINK="${STDOUT_SINK:-file}" # file (mirrors kubelet log file) or null
ENABLE_PERF="${ENABLE_PERF:-0}"
ENABLE_SCHED_METRICS="${ENABLE_SCHED_METRICS:-1}"
ISOLATE_PROXY_CGROUPS="${ISOLATE_PROXY_CGROUPS:-0}"
for switch in "$ENABLE_SCHED_METRICS" "$ISOLATE_PROXY_CGROUPS"; do
  if [[ "$switch" != 0 && "$switch" != 1 ]]; then
    echo "ENABLE_SCHED_METRICS and ISOLATE_PROXY_CGROUPS must be 0 or 1" >&2
    exit 1
  fi
done
PERF_SECS="${PERF_SECS:-15}"
PERF_FREQ="${PERF_FREQ:-999}"
# auto: prefers hardware LBR on x86_64 CPUs with lbr/amd_lbr_v2 (unwinds stripped Envoy C++),
# falls back to dwarf. Override with PERF_CALLGRAPH=lbr|fp|dwarf|none.
PERF_CALLGRAPH="${PERF_CALLGRAPH:-auto}"
OUT_DIR="${OUT_DIR:-$ROOT/results/$(date +%Y%m%d-%H%M%S)-${PROFILE}-c${SERVER_CONCURRENCY}-env${EXTRA_ENV_COUNT}}"

# Optional CPU pinning via taskset (e.g. SERVER_ENVOY_CPUS="0-15")
SERVER_ENVOY_CPUS="${SERVER_ENVOY_CPUS:-}"
CLIENT_ENVOY_CPUS="${CLIENT_ENVOY_CPUS:-}"
LOADGEN_CPUS="${LOADGEN_CPUS:-}"
MOCK_CPUS="${MOCK_CPUS:-}"

ARCH="$(uname -m)"
case "$ARCH" in
  x86_64|amd64) DEFAULT_ENVOY="$ROOT/bin/envoy-linux-amd64" ;;
  aarch64|arm64) DEFAULT_ENVOY="$ROOT/bin/envoy-linux-arm64" ;;
  *) DEFAULT_ENVOY="$ROOT/bin/envoy" ;;
esac
ENVOY_BIN="${ENVOY_BIN:-$DEFAULT_ENVOY}"

if [[ ! -x "$ENVOY_BIN" ]]; then
  echo "Envoy binary not found or not executable: $ENVOY_BIN" >&2
  echo "Run ./scripts/extract-envoy.sh first (or set ENVOY_BIN=...)." >&2
  exit 1
fi

BIN_DIR="$ROOT/bench-bin/target/release"
for b in mock_backend mock_als loadgen; do
  if [[ ! -x "$BIN_DIR/$b" ]]; then
    echo "Missing binary $BIN_DIR/$b — run 'make build' first." >&2
    exit 1
  fi
done

CFG_DIR="$ROOT/configs/generated"
CLIENT_CFG="${CLIENT_CONFIG:-$CFG_DIR/$CLIENT_PROFILE/envoy-client.json}"
SERVER_CFG="${SERVER_CONFIG:-$CFG_DIR/$SERVER_PROFILE/envoy-server.json}"
if [[ ! -f "$CLIENT_CFG" || ! -f "$SERVER_CFG" ]]; then
  python3 "$ROOT/configs/render.py"
fi
if [[ ! -f "$CLIENT_CFG" || ! -f "$SERVER_CFG" ]]; then
  echo "Unknown profile: $PROFILE" >&2
  python3 "$ROOT/configs/render.py" --list >&2
  exit 1
fi

mkdir -p "$OUT_DIR"

if [[ "$CLIENT_PROFILE" == 00-l4-tcp && "$SERVER_PROFILE" != 00-l4-tcp ]]; then
  # The TCP proxy forwards h2 bytes. Advertise h2 so B's HCM selects the
  # HTTP/2 codec during TLS negotiation even though A never parses streams.
  python3 - "$CLIENT_CFG" "$OUT_DIR/envoy-client.json" <<'PY'
import json, sys
from pathlib import Path
cfg = json.loads(Path(sys.argv[1]).read_text())
cluster = cfg["static_resources"]["clusters"][0]
cluster["transport_socket"]["typed_config"]["common_tls_context"]["alpn_protocols"].insert(0, "h2")
Path(sys.argv[2]).write_text(json.dumps(cfg, indent=2) + "\n")
PY
  CLIENT_CFG="$OUT_DIR/envoy-client.json"
fi

PIDS=()
cleanup() {
  for p in "${PIDS[@]:-}"; do
    if kill -0 "$p" 2>/dev/null; then
      kill -TERM "$p" 2>/dev/null || true
    fi
  done
  for _ in $(seq 1 20); do
    local alive=0
    for p in "${PIDS[@]:-}"; do
      if kill -0 "$p" 2>/dev/null; then
        alive=1
      fi
    done
    [[ "$alive" -eq 0 ]] && break
    sleep 0.1
  done
  for p in "${PIDS[@]:-}"; do
    if kill -0 "$p" 2>/dev/null; then
      kill -KILL "$p" 2>/dev/null || true
    fi
  done
  wait 2>/dev/null || true
}
trap cleanup EXIT

wait_tcp() {
  local name="$1"
  local port="$2"
  local pid="$3"
  for _ in $(seq 1 50); do
    if ! kill -0 "$pid" 2>/dev/null; then
      echo "$name exited prematurely — log:" >&2
      cat "$OUT_DIR/${name}.log" >&2 || true
      exit 1
    fi
    if python3 -c "import socket; s=socket.create_connection(('127.0.0.1', ${port}), 0.2); s.close()" >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.1
  done
  echo "Timed out waiting for $name TCP :$port" >&2
  exit 1
}

maybe_taskset() {
  local cpus="$1"
  shift
  if [[ -n "$cpus" ]] && command -v taskset >/dev/null 2>&1; then
    exec taskset -c "$cpus" "$@"
  else
    exec "$@"
  fi
}

# systemd-run --scope execs the command in its own cgroup. The saved PID
# still identifies Envoy for the existing /proc sampler and shutdown path.
run_proxy() {
  local quota="$1" cpus="$2" weight="$3"
  shift 3
  local -a prefix=()
  if [[ -n "$quota" || -n "$weight" || "$ISOLATE_PROXY_CGROUPS" == 1 ]]; then
    prefix=(systemd-run --user --scope --quiet)
    if [[ -n "$quota" ]]; then prefix+=(-p "CPUQuota=$quota" -p CPUQuotaPeriodSec=100ms); fi
    if [[ -n "$weight" ]]; then prefix+=(-p "CPUWeight=$weight"); fi
  fi
  maybe_taskset "$cpus" "${prefix[@]}" "$@"
}

capture_quota() {
  local pid="$1" output="$2" path
  path="$(sed -n 's/^0:://p' "/proc/$pid/cgroup")"
  cat "/sys/fs/cgroup$path/cpu.stat" >"$output.stat"
  cat "/sys/fs/cgroup$path/cpu.max" >"$output.max"
}

# Synthetic catalog values used by the Lua header filters.
build_env_args() {
  local role="$1"
  local -n arr=$2
  arr=()
  # Put the optional service-link variables before the fields that Lua reads.
  for ((i = 1; i <= EXTRA_ENV_COUNT; i++)); do
    arr+=("K8S_SYNTH_SERVICE_${i}_SERVICE_HOST=10.96.$((i / 250)).$((i % 250))")
  done
  arr+=(
    "BENCH_COLLECTION=winter-print-collection"
    "BENCH_EDITION=edition-3"
    "BENCH_SERIES=folio-12-proof"
  )
  if [[ "$role" == "client" ]]; then
    arr+=(
      "BENCH_PATTERN=pinstripes"
      "BENCH_FINISH=matte-silk"
      "BENCH_PAPER=cotton-rag"
      "BENCH_INK=cobalt-blue"
    )
  else
    arr+=(
      "BENCH_PATTERN=checkerboard"
      "BENCH_FINISH=soft-satin"
      "BENCH_PAPER=woven-linen"
      "BENCH_INK=oxide-green"
    )
  fi
}

# 1. Start mock_als (:9001) and mock_backend (:18091)
maybe_taskset "$MOCK_CPUS" "$BIN_DIR/mock_als" \
  --listen 127.0.0.1:9001 \
  --stats-out "$OUT_DIR/als-stats.json" \
  >"$OUT_DIR/mock-als.log" 2>&1 &
PID_ALS=$!
PIDS+=("$PID_ALS")

BACKEND_EXTRA_ARGS=()
if [[ "${SAMPLE_HANDLER_TIMING:-0}" == 1 ]]; then
  BACKEND_EXTRA_ARGS+=(--handler-samples-out "$OUT_DIR/handler-samples.csv")
fi
maybe_taskset "$MOCK_CPUS" "$BIN_DIR/mock_backend" "${BACKEND_EXTRA_ARGS[@]}" \
  --listen 127.0.0.1:18091 \
  --delay-us "$APP_DELAY_US" \
  --stats-out "$OUT_DIR/backend-stats.json" \
  >"$OUT_DIR/mock-backend.log" 2>&1 &
PID_BACKEND=$!
PIDS+=("$PID_BACKEND")

wait_tcp mock-als 9001 "$PID_ALS"
wait_tcp mock-backend 18091 "$PID_BACKEND"

# 2. Start envoy-server (SIDECAR_INBOUND, :15006 -> :18091, admin :15000)
SERVER_STDOUT="$OUT_DIR/envoy-server.stdout.log"
CLIENT_STDOUT="$OUT_DIR/envoy-client.stdout.log"
if [[ "$STDOUT_SINK" == "null" ]]; then
  SERVER_STDOUT="/dev/null"
  CLIENT_STDOUT="/dev/null"
fi

declare -a SERVER_ENV CLIENT_ENV
build_env_args server SERVER_ENV
build_env_args client CLIENT_ENV

run_proxy "${SERVER_CPU_QUOTA:-}" "$SERVER_ENVOY_CPUS" "${SERVER_CPU_WEIGHT:-}" env "${SERVER_ENV[@]}" \
  "$ENVOY_BIN" \
  -c "$SERVER_CFG" \
  --concurrency "$SERVER_CONCURRENCY" \
  --base-id 1 \
  --log-level warn \
  --component-log-level misc:error \
  >"$SERVER_STDOUT" 2>"$OUT_DIR/envoy-server.stderr.log" &
PID_ENVOY_SERVER=$!
PIDS+=("$PID_ENVOY_SERVER")

# 3. Start envoy-client (SIDECAR_OUTBOUND, :15001 -> :15006, admin :15010)
start_client() {
  local config="$1" base_id="$2" cpus="$3"
  run_proxy "${CLIENT_CPU_QUOTA:-}" "$cpus" "${CLIENT_CPU_WEIGHT:-}" env "${CLIENT_ENV[@]}" \
    "$ENVOY_BIN" -c "$config" --concurrency "$CLIENT_CONCURRENCY" \
    --base-id "$base_id" --log-level warn --component-log-level misc:error
}
start_client "$CLIENT_CFG" 2 "$CLIENT_ENVOY_CPUS" \
  >"$CLIENT_STDOUT" 2>"$OUT_DIR/envoy-client.stderr.log" &
PID_ENVOY_CLIENT=$!
PIDS+=("$PID_ENVOY_CLIENT")

LOADGEN_EXTRA_ARGS=()
if [[ -n "${TOTAL_CONNECTIONS:-}" ]]; then
  LOADGEN_EXTRA_ARGS+=(--total-connections "$TOTAL_CONNECTIONS")
else
  LOADGEN_EXTRA_ARGS+=(--connections "$CONNECTIONS")
fi
if [[ -n "${BURST_PERIOD_MS:-}" || -n "${BURST_DUTY_PERCENT:-}" ]]; then
  LOADGEN_EXTRA_ARGS+=(--burst-period-ms "${BURST_PERIOD_MS:-0}" --burst-duty-percent "${BURST_DUTY_PERCENT:-100}")
fi
ADMIN_ENDPOINTS=(server:15000 client:15010)
if [[ "$CALLERS" == 2 ]]; then
  # Reuse the outbound profile and give the second replica its own listeners.
  python3 - "${CLIENT2_CONFIG:-$CLIENT_CFG}" "$OUT_DIR/envoy-client2.json" <<'PY'
import json, sys
from pathlib import Path
cfg = json.loads(Path(sys.argv[1]).read_text())
cfg["admin"]["address"]["socket_address"]["port_value"] = 15011
cfg["static_resources"]["listeners"][0]["address"]["socket_address"]["port_value"] = 15002
node = cfg["node"]
node["metadata"]["NAME"] += "-replica"
node["id"] = node["id"].replace("~bench-client-0.", "~bench-client-0-replica.")
Path(sys.argv[2]).write_text(json.dumps(cfg, indent=2) + "\n")
PY
  CLIENT2_STDOUT="$OUT_DIR/envoy-client2.stdout.log"
  if [[ "$STDOUT_SINK" == "null" ]]; then CLIENT2_STDOUT=/dev/null; fi
  start_client "$OUT_DIR/envoy-client2.json" 3 "${CLIENT2_ENVOY_CPUS:-$CLIENT_ENVOY_CPUS}" \
    >"$CLIENT2_STDOUT" 2>"$OUT_DIR/envoy-client2.stderr.log" &
  PID_ENVOY_CLIENT2=$!
  PIDS+=("$PID_ENVOY_CLIENT2")
  LOADGEN_EXTRA_ARGS+=(--second-target http://127.0.0.1:15002)
  ADMIN_ENDPOINTS+=(client2:15011)
fi

wait_ready() {
  local name="$1"
  local port="$2"
  local pid="$3"
  for _ in $(seq 1 100); do
    if ! kill -0 "$pid" 2>/dev/null; then
      echo "$name exited prematurely — stderr:" >&2
      cat "$OUT_DIR/${name}.stderr.log" >&2 || true
      exit 1
    fi
    if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${port}/ready', timeout=0.5).read()" >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.1
  done
  echo "Timed out waiting for $name on :$port" >&2
  exit 1
}

wait_ready envoy-server 15000 "$PID_ENVOY_SERVER"
wait_ready envoy-client 15010 "$PID_ENVOY_CLIENT"
if [[ "$CALLERS" == 2 ]]; then wait_ready envoy-client2 15011 "$PID_ENVOY_CLIENT2"; fi

# 4. Run loadgen + sample exact /proc/<pid>/stat CPU ticks across steady state
rm -f -- "$OUT_DIR/measurement-start.ns" "$OUT_DIR/scheduler.jsonl" "$OUT_DIR/scheduler-summary.json"
if [[ "$ENABLE_SCHED_METRICS" == 1 ]]; then
  LOADGEN_EXTRA_ARGS+=(--measurement-start-file "$OUT_DIR/measurement-start.ns")
fi
maybe_taskset "$LOADGEN_CPUS" "$BIN_DIR/loadgen" \
  --target http://127.0.0.1:15001 \
  "${LOADGEN_EXTRA_ARGS[@]}" \
  --target-rps "$TARGET_RPS" \
  --max-in-flight-per-conn "$MAX_IN_FLIGHT" \
  --payload-bytes "$PAYLOAD_BYTES" \
  --warmup-secs "$WARMUP_SECS" \
  --duration-secs "$DURATION_SECS" \
  --out-json "$OUT_DIR/loadgen.json" \
  >"$OUT_DIR/loadgen.stdout.log" 2>"$OUT_DIR/loadgen.stderr.log" &
PID_LOADGEN=$!
PIDS+=("$PID_LOADGEN")

if [[ "$ENABLE_SCHED_METRICS" == 1 ]]; then
  sides=("server=$PID_ENVOY_SERVER" "client=$PID_ENVOY_CLIENT")
  if [[ "$CALLERS" == 2 ]]; then sides+=("client2=$PID_ENVOY_CLIENT2"); fi
  python3 "$ROOT/scripts/sample-scheduler.py" "$OUT_DIR" "$PID_LOADGEN" "$DURATION_SECS" "${sides[@]}" &
  PID_SCHED=$!
  PIDS+=("$PID_SCHED")
fi

# Wait for warmup to finish before starting CPU & perf measurement
sleep "$WARMUP_SECS"

read_proc_ticks() {
  python3 - "$1" <<'PY'
import sys
pid = int(sys.argv[1])
with open(f"/proc/{pid}/stat", "r") as f:
    raw = f.read()
# Handle comm containing spaces/parens by slicing after the last ')'
after = raw[raw.rfind(")") + 2:].split()
utime = int(after[11])
stime = int(after[12])
print(f"{utime} {stime}")
PY
}

read_rss_mib() {
  python3 - "$1" <<'PY'
import sys
pid = int(sys.argv[1])
rss_kb = 0
with open(f"/proc/{pid}/status", "r") as f:
    for line in f:
        if line.startswith("VmRSS:"):
            rss_kb = int(line.split()[1])
            break
print(f"{rss_kb / 1024.0:.1f}")
PY
}

T0_NS="$(date +%s%N)"
SRV_T0="$(read_proc_ticks "$PID_ENVOY_SERVER")"
CLI_T0="$(read_proc_ticks "$PID_ENVOY_CLIENT")"
BACKEND_T0="$(read_proc_ticks "$PID_BACKEND")"
ALS_T0="$(read_proc_ticks "$PID_ALS")"
LG_T0="$(read_proc_ticks "$PID_LOADGEN")"
if [[ -n "${SERVER_CPU_QUOTA:-}" ]]; then capture_quota "$PID_ENVOY_SERVER" "$OUT_DIR/server-start"; fi
if [[ -n "${CLIENT_CPU_QUOTA:-}" ]]; then capture_quota "$PID_ENVOY_CLIENT" "$OUT_DIR/client-start"; fi
CLI2_T0="0 0"
if [[ "$CALLERS" == 2 ]]; then
  CLI2_T0="$(read_proc_ticks "$PID_ENVOY_CLIENT2")"
  if [[ -n "${CLIENT_CPU_QUOTA:-}" ]]; then capture_quota "$PID_ENVOY_CLIENT2" "$OUT_DIR/client2-start"; fi
fi

PID_PERF=""
if [[ "$ENABLE_PERF" == "1" ]] && command -v perf >/dev/null 2>&1; then
  CG="$PERF_CALLGRAPH"
  if [[ "$CG" == "auto" ]]; then
    if grep -qE '\b(amd_lbr_v2|arch_lbr|lbr)\b' /proc/cpuinfo 2>/dev/null \
      && perf record -g --call-graph lbr -p "$PID_ENVOY_SERVER" -o /dev/null -- sleep 0.05 >/dev/null 2>&1; then
      CG="lbr"
    elif perf record -g --call-graph fp -p "$PID_ENVOY_SERVER" -o /dev/null -- sleep 0.05 >/dev/null 2>&1; then
      CG="fp"
    else
      CG="dwarf"
    fi
  fi
  PERF_ARGS=(-F "$PERF_FREQ" -p "$PID_ENVOY_SERVER" -o "$OUT_DIR/envoy-server.perf.data")
  if [[ "$CG" != "none" ]]; then
    PERF_ARGS+=(-g --call-graph "$CG")
  fi
  echo "Recording perf (--call-graph ${CG}) for ${PERF_SECS}s on envoy-server pid=${PID_ENVOY_SERVER}..."
  perf record "${PERF_ARGS[@]}" -- sleep "$PERF_SECS" >"$OUT_DIR/perf.log" 2>&1 &
  PID_PERF=$!
fi

# Sample until ~1s before loadgen finishes so PID_LOADGEN is still alive
SAMPLE_SLEEP=$(( DURATION_SECS > 2 ? DURATION_SECS - 1 : 1 ))
sleep "$SAMPLE_SLEEP"

T1_NS="$(date +%s%N)"
SRV_T1="$(read_proc_ticks "$PID_ENVOY_SERVER")"
CLI_T1="$(read_proc_ticks "$PID_ENVOY_CLIENT")"
BACKEND_T1="$(read_proc_ticks "$PID_BACKEND")"
ALS_T1="$(read_proc_ticks "$PID_ALS")"
LG_T1="$(read_proc_ticks "$PID_LOADGEN" 2>/dev/null || echo "$LG_T0")"
SRV_RSS="$(read_rss_mib "$PID_ENVOY_SERVER")"
CLI_RSS="$(read_rss_mib "$PID_ENVOY_CLIENT")"
if [[ -n "${SERVER_CPU_QUOTA:-}" ]]; then capture_quota "$PID_ENVOY_SERVER" "$OUT_DIR/server-end"; fi
if [[ -n "${CLIENT_CPU_QUOTA:-}" ]]; then capture_quota "$PID_ENVOY_CLIENT" "$OUT_DIR/client-end"; fi
CLI2_T1="0 0"
CLI2_RSS=0
if [[ "$CALLERS" == 2 ]]; then
  CLI2_T1="$(read_proc_ticks "$PID_ENVOY_CLIENT2")"
  CLI2_RSS="$(read_rss_mib "$PID_ENVOY_CLIENT2")"
  if [[ -n "${CLIENT_CPU_QUOTA:-}" ]]; then capture_quota "$PID_ENVOY_CLIENT2" "$OUT_DIR/client2-end"; fi
fi

if [[ -n "$PID_PERF" ]]; then
  wait "$PID_PERF" || true
  if [[ -s "$OUT_DIR/envoy-server.perf.data" ]]; then
    perf report --stdio --no-children --call-graph none --sort dso,symbol \
      -i "$OUT_DIR/envoy-server.perf.data" --percent-limit 0.5 \
      >"$OUT_DIR/perf-top.txt" 2>&1 || true
    perf report --stdio --children --call-graph none --sort dso,symbol \
      -i "$OUT_DIR/envoy-server.perf.data" --percent-limit 1.0 \
      >"$OUT_DIR/perf-children.txt" 2>&1 || true
    python3 "$ROOT/scripts/analyze-perf.py" "$OUT_DIR/envoy-server.perf.data" \
      >"$OUT_DIR/perf-summary.stdout.txt" 2>&1 || true
  else
    echo "WARNING: perf produced empty envoy-server.perf.data — perf.log:" >&2
    cat "$OUT_DIR/perf.log" >&2 || true
  fi
fi

wait "$PID_LOADGEN"
if [[ "$ENABLE_SCHED_METRICS" == 1 ]]; then wait "$PID_SCHED"; fi

# Capture Envoy stats before shutting down
python3 - "$OUT_DIR" "${ADMIN_ENDPOINTS[@]}" <<'PY_STATS'
import sys, urllib.request
from pathlib import Path
for endpoint in sys.argv[2:]:
    side, port = endpoint.split(":")
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/stats", timeout=3) as response:
            (Path(sys.argv[1]) / f"envoy-{side}.stats.txt").write_bytes(response.read())
    except OSError as error:
        print(f"Could not capture {side} stats: {error}", file=sys.stderr)
PY_STATS

# Gracefully terminate Envoys first so active HTTP/2 streams close before mocks shut down
proxies=("$PID_ENVOY_CLIENT" "$PID_ENVOY_SERVER")
if [[ "$CALLERS" == 2 ]]; then proxies+=("$PID_ENVOY_CLIENT2"); fi
kill -TERM "${proxies[@]}" 2>/dev/null || true
wait "${proxies[@]}" 2>/dev/null || true

kill -TERM "$PID_BACKEND" "$PID_ALS" 2>/dev/null || true
for _ in $(seq 1 30); do
  if ! kill -0 "$PID_BACKEND" 2>/dev/null && ! kill -0 "$PID_ALS" 2>/dev/null; then
    break
  fi
  sleep 0.1
done
kill -KILL "$PID_BACKEND" "$PID_ALS" 2>/dev/null || true
wait "$PID_BACKEND" "$PID_ALS" 2>/dev/null || true

STDOUT_BYTES=0
if [[ "$STDOUT_SINK" == "file" && -f "$SERVER_STDOUT" ]]; then
  STDOUT_BYTES="$(stat -c %s "$SERVER_STDOUT" 2>/dev/null || echo 0)"
  # Truncate huge stdout access log after recording its size so disk doesn't fill during matrix runs
  if [[ "${KEEP_STDOUT_LOGS:-0}" != "1" ]]; then
    : >"$SERVER_STDOUT"
    : >"$CLIENT_STDOUT"
    if [[ "$CALLERS" == 2 ]]; then : >"$CLIENT2_STDOUT"; fi
  fi
fi

# Combine everything into result.json
python3 - "$OUT_DIR" "$PROFILE" "$SERVER_CONCURRENCY" "$CLIENT_CONCURRENCY" "$EXTRA_ENV_COUNT" "$STDOUT_SINK" "$STDOUT_BYTES" "$T0_NS" "$T1_NS" "$SRV_T0" "$SRV_T1" "$CLI_T0" "$CLI_T1" "$BACKEND_T0" "$BACKEND_T1" "$ALS_T0" "$ALS_T1" "$LG_T0" "$LG_T1" "$SRV_RSS" "$CLI_RSS" "$CLIENT_PROFILE" "$SERVER_PROFILE" "$APP_DELAY_US" "$CLI2_T0" "$CLI2_T1" "$CLI2_RSS" "$CALLERS" <<'PY'
import json, os, sys
from pathlib import Path

(
    out_dir, profile, srv_conc, cli_conc, extra_env, stdout_sink, stdout_bytes,
    t0_ns, t1_ns, srv_t0, srv_t1, cli_t0, cli_t1, backend_t0, backend_t1,
    als_t0, als_t1, lg_t0, lg_t1, srv_rss, cli_rss, client_profile, server_profile, app_delay_us,
    cli2_t0, cli2_t1, cli2_rss, callers,
) = sys.argv[1:]

clk_tck = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
wall_s = max((int(t1_ns) - int(t0_ns)) / 1e9, 1e-6)

def vcores(t0: str, t1: str) -> dict:
    u0, s0 = map(int, t0.split())
    u1, s1 = map(int, t1.split())
    du = (u1 - u0) / clk_tck / wall_s
    ds = (s1 - s0) / clk_tck / wall_s
    return {"total": round(du + ds, 3), "user": round(du, 3), "sys": round(ds, 3)}

out = Path(out_dir)
loadgen = json.loads((out / "loadgen.json").read_text())
backend = json.loads((out / "backend-stats.json").read_text()) if (out / "backend-stats.json").exists() else {}
als = json.loads((out / "als-stats.json").read_text()) if (out / "als-stats.json").exists() else {}

res = {
    "profile": profile,
    "client_profile": client_profile,
    "server_profile": server_profile,
    "app_delay_us": int(app_delay_us),
    "callers": int(callers),
    "server_concurrency": int(srv_conc),
    "client_concurrency": int(cli_conc),
    "extra_env_count": int(extra_env),
    "stdout_sink": stdout_sink,
    "server_stdout_bytes": int(stdout_bytes),
    "sample_wall_secs": round(wall_s, 3),
    "cpu_vcores": {
        "envoy_server": vcores(srv_t0, srv_t1),
        "envoy_client": vcores(cli_t0, cli_t1),
        "mock_backend": vcores(backend_t0, backend_t1),
        "mock_als": vcores(als_t0, als_t1),
        "loadgen": vcores(lg_t0, lg_t1),
    },
    "rss_mib": {
        "envoy_server": float(srv_rss),
        "envoy_client": float(cli_rss),
    },
    "loadgen": loadgen,
    "mock_backend": backend,
    "mock_als": als,
}
if int(callers) == 2:
    res["cpu_vcores"]["envoy_client2"] = vcores(cli2_t0, cli2_t1)
    res["rss_mib"]["envoy_client2"] = float(cli2_rss)
if "latency_intervals" in loadgen:
    res["scheduler"] = json.loads((out / "scheduler-summary.json").read_text())
(out / "result.json").write_text(json.dumps(res, indent=2) + "\n")

srv = res["cpu_vcores"]["envoy_server"]
cli = res["cpu_vcores"]["envoy_client"]
lat = loadgen["latency"]
client_cpu = f"{cli['total']:.2f}"
if int(callers) == 2:
    client_cpu += f" + {res['cpu_vcores']['envoy_client2']['total']:.2f}"
print(
    f"[{profile}] rps={loadgen['achieved_rps']:.0f} (err={loadgen['err_requests']}) | "
    f"envoy-srv={srv['total']:.2f} vC (u={srv['user']:.2f},s={srv['sys']:.2f}) "
    f"envoy-cli={client_cpu} vC | "
    f"p50={lat['p50_ms']:.2f}ms p99={lat['p99_ms']:.2f}ms "
    f"(conn skew {loadgen['per_conn_p99_min_ms']:.2f}-{loadgen['per_conn_p99_max_ms']:.2f}ms) | "
    f"als_http={als.get('http_entries', 0)} stdout_MB={int(stdout_bytes)/1e6:.1f}"
)
if (out / "perf-summary.txt").exists():
    print(f"Perf summary written to {out / 'perf-summary.txt'}")
if "scheduler" in res:
    sched = res["scheduler"]
    def pct(value):
        return "n/a" if value is None else f"{value:.1f}%"
    print(f"Scheduler intervals={sched['intervals']} | "
          f"peak inbound worker wait={pct(sched['proxies']['server']['peak_worker_wait_pct'])} | "
          f"peak host CPU pressure={pct(sched['peak_host_psi_pct'])} | "
          f"peak per-CPU steal={pct(sched['peak_per_cpu_steal_pct'])} | {out / sched['trace']}")
PY


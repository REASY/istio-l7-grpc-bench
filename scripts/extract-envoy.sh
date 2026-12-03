#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
IMAGE="${1:-${ENVOY_IMAGE:-docker.io/istio/proxyv2:1.29.5}}"
ARCH="${TARGET_ARCH:-$(uname -m)}"

case "$ARCH" in
  x86_64|amd64)
    PLATFORM="linux/amd64"
    OUT="$ROOT/bin/envoy-linux-amd64"
    ;;
  aarch64|arm64)
    PLATFORM="linux/arm64"
    OUT="$ROOT/bin/envoy-linux-arm64"
    ;;
  *)
    echo "Unsupported architecture: $ARCH" >&2
    exit 1
    ;;
esac

mkdir -p "$ROOT/bin"

if [[ -x "$OUT" && "${FORCE:-0}" != "1" ]]; then
  echo "Envoy binary already present: $OUT"
  exit 0
fi

echo "Extracting /usr/local/bin/envoy from $IMAGE ($PLATFORM) -> $OUT"
docker pull --platform "$PLATFORM" "$IMAGE"
CID="$(docker create --platform "$PLATFORM" "$IMAGE")"
trap 'docker rm -f "$CID" >/dev/null 2>&1 || true' EXIT
docker cp "$CID:/usr/local/bin/envoy" "$OUT"
chmod +x "$OUT"

# Convenience symlink on native Linux hosts
if [[ "$(uname -s)" == "Linux" ]]; then
  ln -sf "$(basename "$OUT")" "$ROOT/bin/envoy"
  "$OUT" --version | head -n 2
else
  ls -lh "$OUT"
fi

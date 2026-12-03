#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

if [[ -f ca.pem && -f server.pem && -f server-key.pem && -f client.pem && -f client-key.pem && "${FORCE:-0}" != "1" ]]; then
  echo "Certs already exist in $DIR (set FORCE=1 to regenerate)"
  exit 0
fi

# ECDSA P-256 matches Istio's default Citadel/SPIFFE mTLS workload certificates.
openssl ecparam -name prime256v1 -genkey -noout -out ca-key.pem
openssl req -x509 -new -key ca-key.pem -sha256 -days 3650 \
  -subj "/O=Mesh Benchmark/CN=istio-bench-ca" \
  -out ca.pem

generate_leaf() {
  local name="$1"
  local spiffe_uri="$2"

  openssl ecparam -name prime256v1 -genkey -noout -out "${name}-key.pem"
  openssl req -new -key "${name}-key.pem" \
    -subj "/O=Mesh Benchmark/CN=${name}" \
    -out "${name}.csr"

  cat > "${name}.ext" <<EOF
basicConstraints=CA:FALSE
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth,clientAuth
subjectAltName=URI:${spiffe_uri},DNS:localhost,IP:127.0.0.1
EOF

  openssl x509 -req -in "${name}.csr" -CA ca.pem -CAkey ca-key.pem -CAcreateserial \
    -out "${name}.pem" -days 3650 -sha256 -extfile "${name}.ext"
  rm -f "${name}.csr" "${name}.ext"
}

generate_leaf server "spiffe://cluster.local/ns/bench/sa/bench-server"
generate_leaf client "spiffe://cluster.local/ns/bench/sa/bench-client"
rm -f ca.srl

echo "Generated mTLS certificates in $DIR"

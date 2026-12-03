.PHONY: build certs configs wasm-configs envoy validate smoke matrix perf perf-analyze clean

build:
	cd bench-bin && cargo build --release

certs:
	./certs/generate.sh

configs: certs
	python3 ./configs/render.py

wasm-configs: certs
	cargo build --locked --release --target wasm32-unknown-unknown --target-dir wasm-filter/target --manifest-path wasm-filter/Cargo.toml
	python3 ./configs/render.py

envoy:
	./scripts/extract-envoy.sh

validate: configs
	@set -eu; ARCH=$$(uname -m); \
	case "$$ARCH" in x86_64|amd64) BIN=./bin/envoy-linux-amd64 ;; aarch64|arm64) BIN=./bin/envoy-linux-arm64 ;; *) BIN=./bin/envoy ;; esac; \
	for p in configs/generated/*; do \
	  echo "Validating $$p..."; \
	  "$$BIN" --mode validate --log-level error -c "$$p/envoy-server.json" >/dev/null; \
	  "$$BIN" --mode validate --log-level error -c "$$p/envoy-client.json" >/dev/null; \
	done; \
	echo "All profiles validated cleanly."

smoke: build configs
	TARGET_RPS=4000 CONNECTIONS=16 WARMUP_SECS=2 DURATION_SECS=6 SERVER_CONCURRENCY=4 CLIENT_CONCURRENCY=2 \
	  ./scripts/run-matrix.sh 00-l4-tcp 01-l7-bare 03-l7-lua-verbatim 05-l7-prod-full 06-opt-lua-hoisted 07-opt-no-als-no-stdout

matrix: build configs
	./scripts/run-matrix.sh

perf: build configs
	ENABLE_PERF=1 ./scripts/run-profile.sh "$${PROFILE:-05-l7-prod-full}"

perf-analyze:
	@DATA="$${PERF_DATA:-$$(ls -t results/*/envoy-server.perf.data 2>/dev/null | head -n1)}"; \
	test -n "$$DATA" || { echo "No envoy-server.perf.data found under results/ (pass PERF_DATA=...)"; exit 1; }; \
	python3 ./scripts/analyze-perf.py "$$DATA"

clean:
	rm -rf configs/generated results

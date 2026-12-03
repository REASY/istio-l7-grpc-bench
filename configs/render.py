#!/usr/bin/env python3
"""Render Envoy v3 bootstrap configs for the Istio L7 vs L4 gRPC benchmark."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

# Catalog fixtures exercise header mutation and logging with synthetic names and values.
LUA_OUTBOUND_BASELINE = """function envoy_on_request(request_handle)
  local collection = os.getenv("BENCH_COLLECTION") or "unknown"
  local edition = os.getenv("BENCH_EDITION") or "unknown"
  local pattern = os.getenv("BENCH_PATTERN") or "unknown"
  local series = string.gsub(os.getenv("BENCH_SERIES") or "unknown", "%-proof$", "", 1)
  local finish = os.getenv("BENCH_FINISH") or "unknown"
  local paper = os.getenv("BENCH_PAPER") or "unknown"

  request_handle:headers():replace("x-bench-collection", collection)
  request_handle:headers():replace("x-bench-pattern", pattern)
  request_handle:headers():replace("x-bench-edition", edition)
  request_handle:headers():replace("x-bench-label", collection.."/"..pattern.."/"..edition.."/"..series.."/"..finish.."/"..paper)
  request_handle:headers():replace("x-bench-ink", os.getenv("BENCH_INK") or "unknown")

  request_handle:headers():replace("x-bench-album", collection)
  local caption = pattern.." from the "..collection.." collection"
  request_handle:headers():replace("x-bench-page", "recto")
  request_handle:headers():replace("x-bench-dye", os.getenv("BENCH_INK") or "unknown")
  request_handle:headers():replace("x-bench-caption", caption)
  request_handle:headers():replace("x-bench-print", edition)
end
"""

LUA_INBOUND_BASELINE = """function envoy_on_request(request_handle)
  request_handle:headers():replace("x-bench-dye", os.getenv("BENCH_INK") or "unknown")
  local title = (os.getenv("BENCH_PATTERN") or "unknown").." from the "..(os.getenv("BENCH_COLLECTION") or "unknown").." collection"
  local edition = os.getenv("BENCH_EDITION") or "unknown"
  request_handle:headers():replace("x-bench-page", "verso")
  request_handle:headers():replace("x-bench-title", title)
  request_handle:headers():replace("x-bench-issue", edition)
end

function envoy_on_response(response_handle)
  local collection = os.getenv("BENCH_COLLECTION") or "unknown"
  local pattern = os.getenv("BENCH_PATTERN") or "unknown"
  local series = string.gsub(os.getenv("BENCH_SERIES") or "unknown", "%-proof$", "", 1)
  local edition = os.getenv("BENCH_EDITION") or "unknown"
  local finish = os.getenv("BENCH_FINISH") or "unknown"
  local paper = os.getenv("BENCH_PAPER") or "unknown"
  response_handle:headers():add("x-bench-swatch", paper)
  response_handle:headers():replace("x-bench-imprint", collection.."/"..pattern.."/"..edition.."/"..series.."/"..finish.."/"..paper)
end
"""

# Compute immutable strings once per worker and write the reduced header set.
LUA_OUTBOUND_HOISTED = """local collection = os.getenv("BENCH_COLLECTION") or "unknown"
local edition = os.getenv("BENCH_EDITION") or "unknown"
local pattern = os.getenv("BENCH_PATTERN") or "unknown"
local series = string.gsub(os.getenv("BENCH_SERIES") or "unknown", "%-proof$", "", 1)
local finish = os.getenv("BENCH_FINISH") or "unknown"
local paper = os.getenv("BENCH_PAPER") or "unknown"
local ink = os.getenv("BENCH_INK") or "unknown"
local label = collection.."/"..pattern.."/"..edition.."/"..series.."/"..finish.."/"..paper

function envoy_on_request(request_handle)
  local h = request_handle:headers()
  h:replace("x-bench-collection", collection)
  h:replace("x-bench-pattern", pattern)
  h:replace("x-bench-edition", edition)
  h:replace("x-bench-label", label)
  h:replace("x-bench-ink", ink)
end
"""

LUA_INBOUND_HOISTED = """local collection = os.getenv("BENCH_COLLECTION") or "unknown"
local edition = os.getenv("BENCH_EDITION") or "unknown"
local pattern = os.getenv("BENCH_PATTERN") or "unknown"
local series = string.gsub(os.getenv("BENCH_SERIES") or "unknown", "%-proof$", "", 1)
local finish = os.getenv("BENCH_FINISH") or "unknown"
local paper = os.getenv("BENCH_PAPER") or "unknown"
local ink = os.getenv("BENCH_INK") or "unknown"
local imprint = collection.."/"..pattern.."/"..edition.."/"..series.."/"..finish.."/"..paper

function envoy_on_request(request_handle)
  request_handle:headers():replace("x-bench-dye", ink)
end

function envoy_on_response(response_handle)
  local h = response_handle:headers()
  h:add("x-bench-swatch", paper)
  h:replace("x-bench-imprint", imprint)
end
"""

ALS_OUTBOUND_REQ_HEADERS = [
    "x-bench-page",
    "x-envoy-attempt-count",
    "x-bench-caption",
    "x-bench-title",
    "x-bench-dye",
    "x-envoy-original-path",
    "method",
    "x-bench-print",
    "x-bench-issue",
    "x-request-id",
    "x-bench-label",
    "x-bench-folio",
    "x-bench-margin",
]

ALS_INBOUND_REQ_HEADERS = [*ALS_OUTBOUND_REQ_HEADERS, "authorization"]

ALS_RESP_HEADERS = [
    "x-bench-imprint",
    "x-bench-margin",
]

# Istio-style text access log.
ISTIO_STDOUT_FORMAT = (
    '[%START_TIME%] "%REQ(:METHOD)% %REQ(X-ENVOY-ORIGINAL-PATH?:PATH)% %PROTOCOL%" '
    '%RESPONSE_CODE% %RESPONSE_FLAGS% %RESPONSE_CODE_DETAILS% %CONNECTION_TERMINATION_DETAILS% '
    '"%UPSTREAM_TRANSPORT_FAILURE_REASON%" %BYTES_RECEIVED% %BYTES_SENT% %DURATION% '
    '%RESP(X-ENVOY-UPSTREAM-SERVICE-TIME)% "%REQ(X-FORWARDED-FOR)%" "%REQ(USER-AGENT)%" '
    '"%REQ(X-REQUEST-ID)%" "%REQ(:AUTHORITY)%" "%UPSTREAM_HOST%" %UPSTREAM_CLUSTER_RAW% '
    '%UPSTREAM_LOCAL_ADDRESS% %DOWNSTREAM_LOCAL_ADDRESS% %DOWNSTREAM_REMOTE_ADDRESS% '
    '%REQUESTED_SERVER_NAME% %ROUTE_NAME%\n'
)

ALS_AUTHORITY = "collector.bench.svc.cluster.local"
ALS_CLUSTER_NAME = f"outbound|9001||{ALS_AUTHORITY}"

PROFILES: dict[str, dict[str, Any]] = {
    "00-l4-tcp": {
        "mode": "tcp",
        "istio_stats": False,
        "lua": "none",
        "native_headers": False,
        "http_als": False,
        "tcp_als": True,
        "stdout_log": True,
        "description": "L4 TCP passthrough + STRICT mTLS + TCP ALS",
    },
    "01-l7-bare": {
        "mode": "http2",
        "istio_stats": False,
        "lua": "none",
        "native_headers": False,
        "http_als": False,
        "tcp_als": False,
        "stdout_log": False,
        "description": "Pure L7 HTTP/2 gRPC HCM + STRICT mTLS + header limits + 3ms backoff (no Lua, no ALS, no stdout)",
    },
    "02-l7-istio-stats": {
        "mode": "http2",
        "istio_stats": True,
        "lua": "none",
        "native_headers": False,
        "http_als": False,
        "tcp_als": False,
        "stdout_log": False,
        "description": "01 + Istio built-in C++ peer_metadata & istio_stats HTTP filters",
    },
    "03-l7-lua-verbatim": {
        "mode": "http2",
        "istio_stats": True,
        "lua": "baseline",
        "native_headers": False,
        "http_als": False,
        "tcp_als": False,
        "stdout_log": False,
        "description": "02 + per-RPC catalog header mutations (18 environment lookups, 2 substitutions, 16 header writes)",
    },
    "04-l7-grpc-als": {
        "mode": "http2",
        "istio_stats": True,
        "lua": "baseline",
        "native_headers": False,
        "http_als": True,
        "tcp_als": False,
        "stdout_log": False,
        "description": "03 + 100%-sampled HTTP gRPC access logging to mock_als",
    },
    "05-l7-prod-full": {
        "mode": "http2",
        "istio_stats": True,
        "lua": "baseline",
        "native_headers": False,
        "http_als": True,
        "tcp_als": False,
        "stdout_log": True,
        "description": "04 + unfiltered /dev/stdout access log",
    },
    "06-opt-lua-hoisted": {
        "mode": "http2",
        "istio_stats": True,
        "lua": "hoisted",
        "native_headers": False,
        "http_als": True,
        "tcp_als": False,
        "stdout_log": True,
        "description": "05 with hoisted environment lookups and fewer catalog headers",
    },
    "06b-opt-native-headers": {
        "mode": "http2",
        "istio_stats": True,
        "lua": "none",
        "native_headers": True,
        "http_als": True,
        "tcp_als": False,
        "stdout_log": True,
        "description": "05 with Lua filter completely replaced by native Envoy request/response_headers_to_add",
    },
    "07-opt-no-als-no-stdout": {
        "mode": "http2",
        "istio_stats": True,
        "lua": "none",
        "native_headers": True,
        "http_als": False,
        "tcp_als": False,
        "stdout_log": False,
        "description": "Best-case L7 gRPC: native headers + istio_stats, no HTTP ALS, no /dev/stdout",
    },
}


def make_http_als(side: str) -> dict[str, Any]:
    req_headers = ALS_OUTBOUND_REQ_HEADERS if side == "outbound" else ALS_INBOUND_REQ_HEADERS
    return {
        "name": "envoy.access_loggers.http_grpc",
        "filter": {
            "runtime_filter": {
                "runtime_key": "sampling",
                "percent_sampled": {"numerator": 100, "denominator": "HUNDRED"},
            }
        },
        "typed_config": {
            "@type": "type.googleapis.com/envoy.extensions.access_loggers.grpc.v3.HttpGrpcAccessLogConfig",
            "common_config": {
                "log_name": "bench-http",
                "transport_api_version": "V3",
                "grpc_service": {
                    "envoy_grpc": {
                        "cluster_name": ALS_CLUSTER_NAME,
                        "authority": ALS_AUTHORITY,
                    },
                },
            },
            "additional_request_headers_to_log": req_headers,
            "additional_response_headers_to_log": ALS_RESP_HEADERS,
        },
    }


def make_tcp_als() -> dict[str, Any]:
    return {
        "name": "envoy.access_loggers.tcp_grpc",
        "typed_config": {
            "@type": "type.googleapis.com/envoy.extensions.access_loggers.grpc.v3.TcpGrpcAccessLogConfig",
            "common_config": {
                "log_name": "bench-tcp",
                "transport_api_version": "V3",
                "grpc_service": {
                    "envoy_grpc": {
                        "cluster_name": ALS_CLUSTER_NAME,
                        "authority": ALS_AUTHORITY,
                    },
                },
            },
        },
    }


def make_stdout_log() -> dict[str, Any]:
    return {
        "name": "envoy.access_loggers.file",
        "typed_config": {
            "@type": "type.googleapis.com/envoy.extensions.access_loggers.file.v3.FileAccessLog",
            "path": "/dev/stdout",
            "log_format": {"text_format_source": {"inline_string": ISTIO_STDOUT_FORMAT}},
        },
    }


def make_tls_downstream(certs_dir: Path) -> dict[str, Any]:
    return {
        "name": "envoy.transport_sockets.tls",
        "typed_config": {
            "@type": "type.googleapis.com/envoy.extensions.transport_sockets.tls.v3.DownstreamTlsContext",
            "require_client_certificate": True,
            "common_tls_context": {
                "tls_params": {
                    "tls_minimum_protocol_version": "TLSv1_2",
                    "tls_maximum_protocol_version": "TLSv1_3",
                },
                "alpn_protocols": ["h2", "istio-h2", "istio-peer-exchange", "istio"],
                "tls_certificates": [
                    {
                        "certificate_chain": {"filename": str(certs_dir / "server.pem")},
                        "private_key": {"filename": str(certs_dir / "server-key.pem")},
                    }
                ],
                "validation_context": {
                    "trusted_ca": {"filename": str(certs_dir / "ca.pem")},
                },
            },
        },
    }


def make_tls_upstream(certs_dir: Path, alpn: list[str]) -> dict[str, Any]:
    return {
        "name": "envoy.transport_sockets.tls",
        "typed_config": {
            "@type": "type.googleapis.com/envoy.extensions.transport_sockets.tls.v3.UpstreamTlsContext",
            "sni": "outbound_.8091_._.bench-server.bench.svc.cluster.local",
            "common_tls_context": {
                "tls_params": {
                    "tls_minimum_protocol_version": "TLSv1_2",
                    "tls_maximum_protocol_version": "TLSv1_3",
                },
                "alpn_protocols": alpn,
                "tls_certificates": [
                    {
                        "certificate_chain": {"filename": str(certs_dir / "client.pem")},
                        "private_key": {"filename": str(certs_dir / "client-key.pem")},
                    }
                ],
                "validation_context": {
                    "trusted_ca": {"filename": str(certs_dir / "ca.pem")},
                },
            },
        },
    }


def make_als_cluster(als_port: int) -> dict[str, Any]:
    return {
        "name": ALS_CLUSTER_NAME,
        "type": "STATIC",
        "connect_timeout": "2s",
        "typed_extension_protocol_options": {
            "envoy.extensions.upstreams.http.v3.HttpProtocolOptions": {
                "@type": "type.googleapis.com/envoy.extensions.upstreams.http.v3.HttpProtocolOptions",
                "explicit_http_config": {"http2_protocol_options": {}},
            }
        },
        "load_assignment": {
            "cluster_name": ALS_CLUSTER_NAME,
            "endpoints": [
                {
                    "lb_endpoints": [
                        {
                            "endpoint": {
                                "address": {
                                    "socket_address": {
                                        "address": "127.0.0.1",
                                        "port_value": als_port,
                                    }
                                }
                            }
                        }
                    ]
                }
            ],
        },
    }


def build_http_filters(side: str, spec: dict[str, Any]) -> list[dict[str, Any]]:
    filters: list[dict[str, Any]] = []

    if spec["istio_stats"]:
        # Matches Istio 1.29.5 sidecar filter chain order:
        # outbound: peer_metadata -> grpc_stats -> istio.alpn -> fault -> cors -> istio.stats -> lua -> router
        # inbound:  peer_metadata -> grpc_stats -> fault -> cors -> istio.stats -> lua -> router
        if side == "outbound":
            filters.append(
                {
                    "name": "envoy.filters.http.peer_metadata",
                    "typed_config": {
                        "@type": "type.googleapis.com/io.istio.http.peer_metadata.Config",
                        "upstream_propagation": [{"istio_headers": {}}],
                        "upstream_discovery": [{"istio_headers": {}}],
                    },
                }
            )
        else:
            filters.append(
                {
                    "name": "envoy.filters.http.peer_metadata",
                    "typed_config": {
                        "@type": "type.googleapis.com/io.istio.http.peer_metadata.Config",
                        "downstream_discovery": [{"istio_headers": {}}],
                        "downstream_propagation": [{"istio_headers": {}}],
                    },
                }
            )
        filters.append(
            {
                "name": "envoy.filters.http.grpc_stats",
                "typed_config": {
                    "@type": "type.googleapis.com/envoy.extensions.filters.http.grpc_stats.v3.FilterConfig",
                    "emit_filter_state": True,
                    "stats_for_all_methods": False,
                },
            }
        )
        if side == "outbound":
            filters.append(
                {
                    "name": "istio.alpn",
                    "typed_config": {
                        "@type": "type.googleapis.com/istio.envoy.config.filter.http.alpn.v2alpha1.FilterConfig",
                        "alpn_override": [
                            {"upstream_protocol": "HTTP10", "alpn_override": ["istio-http/1.0", "istio"]},
                            {"upstream_protocol": "HTTP11", "alpn_override": ["istio-http/1.1", "istio"]},
                            {"upstream_protocol": "HTTP2", "alpn_override": ["h2", "istio-h2", "istio"]},
                        ],
                    },
                }
            )
        filters.append(
            {
                "name": "envoy.filters.http.fault",
                "typed_config": {
                    "@type": "type.googleapis.com/envoy.extensions.filters.http.fault.v3.HTTPFault",
                },
            }
        )
        filters.append(
            {
                "name": "envoy.filters.http.cors",
                "typed_config": {
                    "@type": "type.googleapis.com/envoy.extensions.filters.http.cors.v3.Cors",
                },
            }
        )
        filters.append(
            {
                "name": "istio.stats",
                "typed_config": {
                    "@type": "type.googleapis.com/stats.PluginConfig",
                },
            }
        )

    lua_mode = spec["lua"]
    if lua_mode != "none":
        if side == "outbound":
            code = LUA_OUTBOUND_BASELINE if lua_mode == "baseline" else LUA_OUTBOUND_HOISTED
        else:
            code = LUA_INBOUND_BASELINE if lua_mode == "baseline" else LUA_INBOUND_HOISTED
        filters.append(
            {
                "name": "envoy.filters.http.lua",
                "typed_config": {
                    "@type": "type.googleapis.com/envoy.extensions.filters.http.lua.v3.Lua",
                    "default_source_code": {"inline_string": code},
                },
            }
        )

    if spec.get("wasm_module"):
        request, response = build_native_headers(side)
        filters.append(
            {
                "name": "envoy.filters.http.wasm",
                "typed_config": {
                    "@type": "type.googleapis.com/envoy.extensions.filters.http.wasm.v3.Wasm",
                    "config": {
                        "name": f"catalog-{side}",
                        "vm_config": {
                            "runtime": "envoy.wasm.runtime.v8",
                            "code": {"local": {"filename": str(spec["wasm_module"])}},
                        },
                        "configuration": {
                            "@type": "type.googleapis.com/google.protobuf.StringValue",
                            "value": json.dumps({"request": request, "response": response}),
                        },
                    },
                },
            }
        )

    filters.append(
        {
            "name": "envoy.filters.http.router",
            "typed_config": {
                "@type": "type.googleapis.com/envoy.extensions.filters.http.router.v3.Router",
            },
        }
    )
    return filters


def build_native_headers(side: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if side == "outbound":
        req = [
            {"header": {"key": "x-bench-collection", "value": "winter-print-collection"}, "append_action": "OVERWRITE_IF_EXISTS_OR_ADD"},
            {"header": {"key": "x-bench-pattern", "value": "pinstripes"}, "append_action": "OVERWRITE_IF_EXISTS_OR_ADD"},
            {"header": {"key": "x-bench-edition", "value": "edition-3"}, "append_action": "OVERWRITE_IF_EXISTS_OR_ADD"},
            {"header": {"key": "x-bench-label", "value": "winter-print-collection/pinstripes/edition-3/folio-12/matte-silk/cotton-rag"}, "append_action": "OVERWRITE_IF_EXISTS_OR_ADD"},
            {"header": {"key": "x-bench-ink", "value": "cobalt-blue"}, "append_action": "OVERWRITE_IF_EXISTS_OR_ADD"},
        ]
        return req, []
    req = [
        {"header": {"key": "x-bench-dye", "value": "oxide-green"}, "append_action": "OVERWRITE_IF_EXISTS_OR_ADD"},
    ]
    resp = [
        {"header": {"key": "x-bench-swatch", "value": "woven-linen"}, "append_action": "APPEND_IF_EXISTS_OR_ADD"},
        {"header": {"key": "x-bench-imprint", "value": "winter-print-collection/checkerboard/edition-3/folio-12/soft-satin/woven-linen"}, "append_action": "OVERWRITE_IF_EXISTS_OR_ADD"},
    ]
    return req, resp


def build_bootstrap(
    side: str,
    spec: dict[str, Any],
    certs_dir: Path,
    client_port: int,
    server_port: int,
    app_port: int,
    als_port: int,
    admin_port: int,
) -> dict[str, Any]:
    is_outbound = side == "outbound"
    listen_port = client_port if is_outbound else server_port
    upstream_port = server_port if is_outbound else app_port
    upstream_cluster = (
        "outbound|8091||bench-server.bench.svc.cluster.local"
        if is_outbound
        else "inbound|8091||"
    )

    # Istio's peer_metadata filter can also put node metadata on the wire.
    workload = "bench-client" if is_outbound else "bench-server"
    address = "192.0.2.10" if is_outbound else "192.0.2.11"
    node = {
        "id": f"sidecar~{address}~{workload}-0.bench~bench.svc.cluster.local",
        "cluster": f"{workload}.bench",
        "metadata": {
            "NAMESPACE": "bench",
            "WORKLOAD_NAME": workload,
            "NAME": f"{workload}-0",
            "MESH_ID": "bench.example",
            "LABELS": {
                "app": workload,
                "version": "1.0.0",
            },
        },
    }

    clusters: list[dict[str, Any]] = []
    if spec["mode"] == "tcp":
        access_logs: list[dict[str, Any]] = []
        if spec["tcp_als"]:
            access_logs.append(make_tcp_als())
        if spec["stdout_log"]:
            access_logs.append(make_stdout_log())

        net_filter: dict[str, Any] = {
            "name": "envoy.filters.network.tcp_proxy",
            "typed_config": {
                "@type": "type.googleapis.com/envoy.extensions.filters.network.tcp_proxy.v3.TcpProxy",
                "stat_prefix": "outbound_tcp" if is_outbound else "inbound_tcp",
                "cluster": upstream_cluster,
                "access_log": access_logs,
            },
        }
        up_cluster: dict[str, Any] = {
            "name": upstream_cluster,
            "type": "STATIC",
            "connect_timeout": "2s",
            "circuit_breakers": {
                "thresholds": [
                    {
                        "max_connections": 4294967295,
                        "max_pending_requests": 4294967295,
                        "max_requests": 4294967295,
                        "max_retries": 4294967295,
                        "track_remaining": True,
                    }
                ]
            },
            "load_assignment": {
                "cluster_name": upstream_cluster,
                "endpoints": [
                    {
                        "lb_endpoints": [
                            {
                                "endpoint": {
                                    "address": {
                                        "socket_address": {
                                            "address": "127.0.0.1",
                                            "port_value": upstream_port,
                                        }
                                    }
                                }
                            }
                        ]
                    }
                ],
            },
        }
        if is_outbound:
            up_cluster["transport_socket"] = make_tls_upstream(certs_dir, ["istio-peer-exchange", "istio"])
        clusters.append(up_cluster)
    else:
        access_logs = []
        if spec["http_als"]:
            access_logs.append(make_http_als(side))
        if spec["stdout_log"]:
            access_logs.append(make_stdout_log())

        route_obj: dict[str, Any] = {
            "match": {"prefix": "/"},
            "route": {
                "cluster": upstream_cluster,
                "timeout": "0s",
                "retry_policy": {
                    "retry_on": "connect-failure,refused-stream,unavailable,cancelled,retriable-status-codes",
                    "num_retries": 2,
                    "retry_back_off": {"base_interval": "0.003s"},
                },
            },
        }
        if spec["native_headers"]:
            req_h, resp_h = build_native_headers(side)
            if req_h:
                route_obj["request_headers_to_add"] = req_h
            if resp_h:
                route_obj["response_headers_to_add"] = resp_h

        hcm: dict[str, Any] = {
            "@type": "type.googleapis.com/envoy.extensions.filters.network.http_connection_manager.v3.HttpConnectionManager",
            "stat_prefix": "outbound_grpc" if is_outbound else "inbound_grpc",
            "codec_type": "AUTO",
            "common_http_protocol_options": {"max_headers_count": 200},
            "max_request_headers_kb": 96,
            "http2_protocol_options": {},
            "route_config": {
                "name": "outbound_route" if is_outbound else "inbound_route",
                "virtual_hosts": [
                    {
                        "name": "bench_server",
                        "domains": ["*"],
                        "routes": [route_obj],
                    }
                ],
            },
            "http_filters": build_http_filters(side, spec),
            "access_log": access_logs,
        }
        net_filter = {
            "name": "envoy.filters.network.http_connection_manager",
            "typed_config": hcm,
        }

        up_cluster = {
            "name": upstream_cluster,
            "type": "STATIC",
            "connect_timeout": "2s",
            "circuit_breakers": {
                "thresholds": [
                    {
                        "max_connections": 4294967295,
                        "max_pending_requests": 4294967295,
                        "max_requests": 4294967295,
                        "max_retries": 4294967295,
                        "track_remaining": True,
                    }
                ]
            },
            "typed_extension_protocol_options": {
                "envoy.extensions.upstreams.http.v3.HttpProtocolOptions": {
                    "@type": "type.googleapis.com/envoy.extensions.upstreams.http.v3.HttpProtocolOptions",
                    "common_http_protocol_options": {"max_headers_count": 200},
                    "explicit_http_config": {
                        "http2_protocol_options": {},
                    },
                }
            },
            "load_assignment": {
                "cluster_name": upstream_cluster,
                "endpoints": [
                    {
                        "lb_endpoints": [
                            {
                                "endpoint": {
                                    "address": {
                                        "socket_address": {
                                            "address": "127.0.0.1",
                                            "port_value": upstream_port,
                                        }
                                    }
                                }
                            }
                        ]
                    }
                ],
            },
        }
        if is_outbound:
            up_cluster["transport_socket"] = make_tls_upstream(certs_dir, ["h2", "istio-peer-exchange", "istio"])
        clusters.append(up_cluster)

    if spec["http_als"] or spec["tcp_als"]:
        clusters.append(make_als_cluster(als_port))

    filter_chain: dict[str, Any] = {"filters": [net_filter]}
    if not is_outbound:
        filter_chain["transport_socket"] = make_tls_downstream(certs_dir)

    return {
        "node": node,
        "admin": {
            "address": {
                "socket_address": {"address": "127.0.0.1", "port_value": admin_port},
            }
        },
        "static_resources": {
            "listeners": [
                {
                    "name": f"{side}_listener",
                    "traffic_direction": "OUTBOUND" if is_outbound else "INBOUND",
                    "address": {
                        "socket_address": {"address": "127.0.0.1", "port_value": listen_port},
                    },
                    "filter_chains": [filter_chain],
                }
            ],
            "clusters": clusters,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Render Envoy configs for all benchmark profiles")
    parser.add_argument("--out-dir", type=Path, default=Path(__file__).resolve().parent / "generated")
    parser.add_argument("--certs-dir", type=Path, default=Path(__file__).resolve().parent.parent / "certs")
    parser.add_argument("--client-port", type=int, default=15001)
    parser.add_argument("--server-port", type=int, default=15006)
    parser.add_argument("--app-port", type=int, default=18091)
    parser.add_argument("--als-port", type=int, default=9001)
    parser.add_argument("--server-admin-port", type=int, default=15000)
    parser.add_argument("--client-admin-port", type=int, default=15010)
    parser.add_argument("--list", action="store_true", help="List available profile names")
    parser.add_argument("--wasm-module", type=Path, help="Include the optional catalog Wasm profile using this compiled module")
    args = parser.parse_args()

    profiles = PROFILES.copy()
    default_module = (
        Path(__file__).resolve().parents[1]
        / "wasm-filter/target/wasm32-unknown-unknown/release/catalog_headers.wasm"
    )
    wasm_module = args.wasm_module or default_module
    if args.wasm_module and not wasm_module.is_file():
        parser.error(f"Wasm module not found: {wasm_module}")
    if wasm_module.is_file():
        profiles["06c-opt-wasm-headers"] = {
            **profiles["06b-opt-native-headers"],
            "native_headers": False,
            "wasm_module": wasm_module.resolve(),
            "description": "Full L7 with eight catalog header writes in a V8 Proxy-Wasm filter",
        }

    if args.list:
        for name, spec in profiles.items():
            print(f"{name:24s}  {spec['description']}")
        return

    certs_dir = args.certs_dir.resolve()
    args.out_dir.mkdir(parents=True, exist_ok=True)

    for name, spec in profiles.items():
        pdir = args.out_dir / name
        pdir.mkdir(parents=True, exist_ok=True)

        client_cfg = build_bootstrap(
            "outbound",
            spec,
            certs_dir,
            args.client_port,
            args.server_port,
            args.app_port,
            args.als_port,
            args.client_admin_port,
        )
        server_cfg = build_bootstrap(
            "inbound",
            spec,
            certs_dir,
            args.client_port,
            args.server_port,
            args.app_port,
            args.als_port,
            args.server_admin_port,
        )
        (pdir / "envoy-client.json").write_text(json.dumps(client_cfg, indent=2) + "\n")
        (pdir / "envoy-server.json").write_text(json.dumps(server_cfg, indent=2) + "\n")

    print(f"Rendered {len(profiles)} profiles into {args.out_dir}")


if __name__ == "__main__":
    main()

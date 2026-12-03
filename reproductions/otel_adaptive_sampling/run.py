"""Exercise ddtrace RC with upstream OTel tracing, instrumentation and OTLP export."""

import base64
from collections import Counter
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
from typing import Any
from urllib.request import Request
from urllib.request import urlopen


OUTPUT = Path(os.environ["POC_OUTPUT"])
OUTPUT.mkdir(parents=True, exist_ok=True)
REPOSITORY = Path(os.environ["POC_REPOSITORY"])
CONFIG_PATH = "datadog/2/APM_TRACING/otel-sampling-poc/config"


class ControlPlane:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.response: dict[str, Any] = {}
        self.version = 0
        self.requests: list[dict[str, Any]] = []
        self.spans: list[dict[str, Any]] = []
        self.http_paths: Counter[str] = Counter()
        self.fail_rc = False
        control = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def respond(self, data: bytes, status: int = 200) -> None:
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                with control.lock:
                    control.http_paths[self.path] += 1
                self.respond(json.dumps({"endpoints": ["/v0.7/config"]}).encode())

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if self.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                with control.lock:
                    control.http_paths[self.path] += 1
                if self.path == "/v0.7/config":
                    request = json.loads(body)
                    with control.lock:
                        client = request["client"]
                        control.requests.append(
                            {
                                "products": client["products"],
                                "state": client.get("state", {}),
                                "capabilities": client.get("capabilities"),
                            }
                        )
                        response = json.dumps(control.response).encode()
                        fail = control.fail_rc
                    self.respond(b"{}" if fail else response, 503 if fail else 200)
                elif self.path == "/v1/traces":
                    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

                    request = ExportTraceServiceRequest.FromString(body)
                    decoded = []
                    for resource_spans in request.resource_spans:
                        resource = {a.key: a.value.string_value for a in resource_spans.resource.attributes}
                        for scope in resource_spans.scope_spans:
                            for span in scope.spans:
                                decoded.append(
                                    {
                                        "trace_id": span.trace_id.hex(),
                                        "span_id": span.span_id.hex(),
                                        "parent_id": span.parent_span_id.hex(),
                                        "trace_state": span.trace_state,
                                        "name": span.name,
                                        "kind": span.kind,
                                        "scope": scope.scope.name,
                                        "sdk": resource.get("telemetry.sdk.name"),
                                        "service": resource.get("service.name"),
                                    }
                                )
                    with control.lock:
                        control.spans.extend(decoded)
                    self.respond(b"")
                else:
                    self.respond(b"{}", 404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.set_config(None)
        self.thread.start()

    def set_config(self, lib_config: Any) -> None:
        with self.lock:
            self.version += 1
            targets = {}
            files = []
            if lib_config is not None:
                payload = json.dumps(
                    {"service_target": {"service": "otel-adaptive-poc", "env": "poc"}, "lib_config": lib_config}
                ).encode()
                targets[CONFIG_PATH] = {
                    "custom": {"v": self.version},
                    "hashes": {"sha256": hashlib.sha256(payload).hexdigest()},
                    "length": len(payload),
                }
                files = [{"path": CONFIG_PATH, "raw": base64.b64encode(payload).decode()}]
            document = {
                "signed": {
                    "_type": "targets",
                    "custom": {"opaque_backend_state": ""},
                    "expires": "2033-01-22T14:42:43Z",
                    "spec_version": "1.0",
                    "targets": targets,
                    "version": self.version,
                },
                "signatures": [],
            }
            self.response = {
                "targets": base64.b64encode(json.dumps(document).encode()).decode(),
                "target_files": files,
                "client_configs": list(targets),
            }

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def wait_until(predicate: Any, label: str, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("timed out waiting for " + label)


def main() -> None:
    control = ControlPlane()
    os.environ.update(
        {
            "DD_TRACE_AGENT_URL": control.url,
            "DD_SERVICE": "otel-adaptive-poc",
            "DD_ENV": "poc",
            "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false",
            "DD_TRACE_OTEL_ENABLED": "false",
            "_DD_GLOBAL_TRACER_INIT": "false",
            "DD_DATA_STREAMS_ENABLED": "false",
            "DD_REMOTE_CONFIGURATION_ENABLED": "true",
            "DD_REMOTE_CONFIG_POLL_INTERVAL_SECONDS": "0.2",
            "OTEL_PYTHON_CONTEXT": "contextvars_context",
        }
    )

    from flask import Flask
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.flask import FlaskInstrumentor
    from opentelemetry.instrumentation.requests import RequestsInstrumentor
    from opentelemetry.instrumentation.sqlite3 import SQLite3Instrumentor
    from opentelemetry.propagate import set_global_textmap
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
    import requests
    from werkzeug.serving import make_server

    import ddtrace
    from ddtrace.internal.opentelemetry.adaptive_sampling import RemoteConfigSampler
    from ddtrace.internal.remoteconfig.worker import remoteconfig_poller

    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    sampler = RemoteConfigSampler("otel-adaptive-poc", local_rate=1)
    provider = TracerProvider(sampler=sampler, resource=Resource.create({"service.name": "otel-adaptive-poc"}))
    provider.add_span_processor(SimpleSpanProcessor(OTLPSpanExporter(endpoint=control.url + "/v1/traces")))
    trace.set_tracer_provider(provider)
    set_global_textmap(TraceContextTextMapPropagator())
    RequestsInstrumentor().instrument(tracer_provider=provider)
    SQLite3Instrumentor().instrument(tracer_provider=provider)

    downstream = Flask("downstream")

    @downstream.get("/db")
    def query() -> dict[str, Any]:
        connection = sqlite3.connect(":memory:")
        value = connection.cursor().execute("SELECT 42").fetchone()[0]
        connection.close()
        return {"value": value}

    FlaskInstrumentor().instrument_app(downstream, tracer_provider=provider)
    downstream_server = make_server("127.0.0.1", 0, downstream, threaded=True)
    downstream_url = "http://127.0.0.1:%d/db" % downstream_server.server_port
    frontend = Flask("frontend")

    @frontend.get("/items/<item_id>")
    def item(item_id: str) -> dict[str, Any]:
        response = requests.get(downstream_url, timeout=5)
        response.raise_for_status()
        return {"id": item_id, "downstream": response.json()}

    @frontend.get("/health")
    def health() -> str:
        return "ok"

    FlaskInstrumentor().instrument_app(frontend, tracer_provider=provider)
    frontend_server = make_server("127.0.0.1", 0, frontend, threaded=True)
    frontend_url = "http://127.0.0.1:%d" % frontend_server.server_port
    servers = [downstream_server, frontend_server]
    threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in servers]
    for thread in threads:
        thread.start()
    checks = []
    cases = []

    def check(name: str, passed: bool) -> None:
        checks.append({"name": name, "passed": bool(passed)})
        if not passed:
            raise AssertionError(name)

    def policy(config: Any) -> None:
        before = sampler.root_sampler.policy.revision
        control.set_config(config)
        wait_until(lambda: sampler.root_sampler.policy.revision > before, "RC policy delivery")

    def journey(label: str, count: int = 4, path: str = "/items/42", headers: Any = None) -> list[dict[str, Any]]:
        before = len(control.spans)
        for _ in range(count):
            with urlopen(Request(frontend_url + path, headers=headers or {}), timeout=5) as response:
                check(label + " request succeeds", response.status == 200)
                response.read()
        provider.force_flush()
        time.sleep(0.05)
        spans = control.spans[before:]
        cases.append(
            {
                "name": label,
                "requests": count,
                "spans": len(spans),
                "policy_revision": sampler.root_sampler.policy.revision,
                "policy_source": sampler.root_sampler.policy.source,
            }
        )
        return spans

    try:
        sampler.start()
        wait_until(lambda: len(control.requests) > 0, "real RC HTTP poll")
        check("native RC client is initialized", remoteconfig_poller._client._native is not None)
        check("only APM_TRACING is subscribed", all(r["products"] == ["APM_TRACING"] for r in control.requests))
        spans = journey("local fallback")
        check("local fallback exports four complete journeys", len(spans) == 16)

        policy({"tracing_sampling_rate": 0})
        check("remote zero exports no spans", len(journey("remote zero")) == 0)
        policy({"tracing_sampling_rate": 1})
        check("remote one exports all spans", len(journey("remote one")) == 16)

        rules = [
            {"service": "otel-adaptive-poc", "resource": "GET /health", "sample_rate": 0, "provenance": "dynamic"},
            {
                "service": "otel-adaptive-poc",
                "resource": "GET /items/<item_id>",
                "sample_rate": 1,
                "provenance": "dynamic",
            },
        ]
        policy({"tracing_sampling_rules": rules, "tracing_sampling_rate": 0})
        check("route rule keeps item journeys", len(journey("route keep")) == 16)
        check("route rule drops health journeys", len(journey("route drop", path="/health")) == 0)

        policy({"tracing_sampling_rate": 1})
        tracer = provider.get_tracer("poc.inflight")
        with tracer.start_as_current_span("inflight-root") as root:
            before_revision = sampler.root_sampler.policy.revision
            policy({"tracing_sampling_rate": 0})
            with tracer.start_as_current_span("inflight-child") as child:
                check("inflight child retains parent decision", child.is_recording())
                check(
                    "inflight child retains parent trace",
                    root.get_span_context().trace_id == child.get_span_context().trace_id,
                )
            check("policy changed while root was open", sampler.root_sampler.policy.revision > before_revision)

        sampled = {
            "traceparent": "00-11111111111111111111111111111111-2222222222222222-01",
            "tracestate": "vendor=retained",
        }
        remote_spans = journey("sampled remote parent with zero local policy", count=1, headers=sampled)
        check("sampled remote parent is honored", len(remote_spans) == 4)
        root_server = next(s for s in remote_spans if s["name"].startswith("GET /items"))
        check("remote parent ID is preserved", root_server["parent_id"] == "2222222222222222")
        check(
            "remote trace ID is preserved",
            all(s["trace_id"] == "11111111111111111111111111111111" for s in remote_spans),
        )
        check("foreign tracestate is preserved", all("vendor=retained" in s["trace_state"] for s in remote_spans))

        policy({"tracing_sampling_rate": 1})
        unsampled = {"traceparent": "00-33333333333333333333333333333333-4444444444444444-00"}
        check(
            "unsampled remote parent is honored",
            len(journey("unsampled remote parent", count=1, headers=unsampled)) == 0,
        )

        policy({"tracing_sampling_rate": 0})
        before_error = len(control.requests)
        control.fail_rc = True
        wait_until(lambda: len(control.requests) >= before_error + 3, "RC outage polls")
        check("fetch failure retains working policy", len(journey("RC outage")) == 0)
        control.fail_rc = False

        policy(None)
        check("policy deletion restores local fallback", sampler.root_sampler.policy.source == "local")
        check("restored fallback exports all journeys", len(journey("deleted policy")) == 16)

        policy({"tracing_sampling_rate": 0})
        before = sampler.root_sampler.policy.revision
        control.set_config({"tracing_sampling_rate": "invalid"})
        wait_until(lambda: sampler.root_sampler.last_error is not None, "invalid policy rejection")
        check("invalid policy retains working snapshot", sampler.root_sampler.policy.revision == before)
        check("invalid policy keeps prior zero decision", len(journey("invalid policy")) == 0)
        wait_until(
            lambda: any(
                state.get("version") == control.version and state.get("apply_state") == 3
                for request in control.requests
                for state in request["state"].get("config_states", [])
            ),
            "invalid policy error acknowledgement",
        )
        check("invalid policy is reported as an RC apply error", True)

        modules = sorted(sys.modules)
        blocked = [
            name
            for name in modules
            if name
            in (
                "ddtrace.trace",
                "ddtrace._trace.tracer",
                "ddtrace._trace.sampler",
                "ddtrace.internal.writer",
                "ddtrace.internal.products",
            )
            or name.startswith(("ddtrace.contrib.internal.", "ddtrace.appsec.", "ddtrace.profiling."))
        ]
        check("native tracer and DD integrations are absent", not blocked)
        check("provider remains upstream", type(trace.get_tracer_provider()).__module__ == "opentelemetry.sdk.trace")
        check("OTLP resource keeps upstream SDK identity", all(s["sdk"] == "opentelemetry" for s in control.spans))
        scopes = {s["scope"] for s in control.spans}
        check(
            "Flask Requests and SQLite instrumentations are upstream",
            {
                "opentelemetry.instrumentation.flask",
                "opentelemetry.instrumentation.requests",
                "opentelemetry.instrumentation.sqlite3",
            }
            <= scopes,
        )
        check(
            "no native trace upload routes are used",
            not any(p.startswith(("/v0.4/traces", "/v0.5/traces")) for p in control.http_paths),
        )

        first_journeys = control.spans[:16]
        for trace_id in {s["trace_id"] for s in first_journeys}:
            group = [s for s in first_journeys if s["trace_id"] == trace_id]
            ids = {s["span_id"] for s in group}
            check("complete journey has four spans", len(group) == 4)
            check("complete journey has one root", sum(not s["parent_id"] for s in group) == 1)
            check("every child has a local parent", all(not s["parent_id"] or s["parent_id"] in ids for s in group))
            frontend_span = next(s for s in group if not s["parent_id"])
            client_span = next(s for s in group if s["scope"] == "opentelemetry.instrumentation.requests")
            backend_span = next(s for s in group if s["name"] == "GET /db")
            database_span = next(s for s in group if s["scope"] == "opentelemetry.instrumentation.sqlite3")
            check("HTTP client belongs to frontend", client_span["parent_id"] == frontend_span["span_id"])
            check("backend continues HTTP client", backend_span["parent_id"] == client_span["span_id"])
            check("database belongs to backend", database_span["parent_id"] == backend_span["span_id"])

        result = {
            "checks": checks,
            "passed": sum(c["passed"] for c in checks),
            "total": len(checks),
            "cases": cases,
            "http_paths": dict(control.http_paths),
            "provider": type(provider).__module__,
            "ddtrace_version": ddtrace.__version__,
            "native_client": type(remoteconfig_poller._client._native).__name__,
            "root_decisions": [
                {"revision": revision, "resource": resource, "sampled": sampled, "count": count}
                for (revision, resource, sampled), count in sampler.root_sampler.decisions.items()
            ],
            "loaded_forbidden_modules": blocked,
            "instrumentation_scopes": sorted(scopes),
            "limitations": [
                "loopback mock Agent; no Datadog backend or adaptive target controller",
                "head sampling for distributed roots; child decisions use upstream ParentBased",
                "no full sampling probability metadata or product statistics qualification",
            ],
        }
        (OUTPUT / "result.json").write_text(json.dumps(result, indent=2) + "\n")
        (OUTPUT / "spans.json").write_text(json.dumps(control.spans, indent=2) + "\n")
        (OUTPUT / "rc-requests.json").write_text(json.dumps(control.requests, indent=2) + "\n")
        print(json.dumps({"passed": result["passed"], "total": result["total"], "cases": cases}, indent=2))
    finally:
        (OUTPUT / "last-observations.json").write_text(
            json.dumps({"checks": checks, "cases": cases, "spans": control.spans}, indent=2) + "\n"
        )
        sampler.stop()
        provider.shutdown()
        RequestsInstrumentor().uninstrument()
        SQLite3Instrumentor().uninstrument()
        for server in servers:
            server.shutdown()
            server.server_close()
        for thread in threads:
            thread.join(timeout=5)
        control.close()


if __name__ == "__main__":
    main()

"""Show that security HTTP data can be forwarded without changing OTel metadata."""

import json
import os
from typing import Any


os.environ.update(
    DD_APPSEC_ENABLED="false",
    DD_IAST_ENABLED="false",
    DD_LLMOBS_ENABLED="false",
    DD_AI_GUARD_ENABLED="false",
    DD_TRACE_CLIENT_IP_ENABLED="true",
    DD_REMOTE_CONFIGURATION_ENABLED="false",
    DD_INSTRUMENTATION_TELEMETRY_ENABLED="false",
)

from ddtrace.internal.opentelemetry.instrumentation import patch  # noqa: E402


patch("flask")

from opentelemetry import trace  # noqa: E402

from ddtrace import config  # noqa: E402
from ddtrace import tracer  # noqa: E402
from ddtrace._trace.processor import TraceProcessor  # noqa: E402
from ddtrace.contrib.internal.trace_utils import set_http_meta  # noqa: E402
from ddtrace.internal import core  # noqa: E402


class Drop(TraceProcessor):
    def process_trace(self, spans: list[Any]) -> None:
        return None


events: list[tuple[object, ...]] = []


def capture(*args: object) -> None:
    events.append(args)


tracer.configure(trace_processors=[Drop()])
config.flask.http.trace_headers(["x-example"])
core.on("set_http_meta_for_asm", capture)
try:
    otel_tracer = trace.get_tracer("http-meta-demo")
    with otel_tracer.start_as_current_span(
        "GET /items/{id}",
        kind=trace.SpanKind.SERVER,
        attributes={"http.request.method": "GET", "http.route": "/items/{id}", "http.response.status_code": 200},
    ) as span:
        native = tracer.current_span()
        if native is None:
            raise RuntimeError("Expected an active native backing span")
        before = native.get_tags(), native.get_metrics(), native.resource, native.error
        headers = {"X-Forwarded-For": "8.8.8.8", "X-Example": "synthetic"}
        set_http_meta(
            native,
            config.flask,
            set_tracing_tags=False,
            method="GET",
            raw_uri="https://example.invalid/items/1?q=synthetic",
            route="/items/{id}",
            parsed_query={"q": "synthetic"},
            request_path_params={"id": "1"},
            request_headers=headers,
            request_body={"value": ["synthetic"]},
            peer_ip="127.0.0.1",
            headers_are_case_sensitive=True,
        )
        set_http_meta(
            native, config.flask, status_code=503, response_headers={"x-result": "synthetic"}, set_tracing_tags=False
        )
        after = native.get_tags(), native.get_metrics(), native.resource, native.error
        if before != after or len(events) != 2:
            raise RuntimeError("Security forwarding changed tracing metadata or missed an event")
        if events[0][1] != "8.8.8.8" or events[0][5] is not headers or events[1][10] != 503:
            raise RuntimeError("Security event data was not preserved")
        print(json.dumps({"span_metadata_unchanged": True, "security_events": len(events), "request_ip": events[0][1]}))
finally:
    core.reset_listeners("set_http_meta_for_asm", capture)
    tracer.shutdown()

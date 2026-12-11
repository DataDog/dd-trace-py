import importlib.util
import sys

import pytest

from tests.opentelemetry.utils import worker_port


requires_grpc_test_server = pytest.mark.skipif(
    importlib.util.find_spec("grpc") is None,
    reason="The gRPC test receiver is not available in this environment",
)

requires_unix_socket = pytest.mark.skipif(sys.platform == "win32", reason="Unix domain sockets require Unix")

requires_otlp_protobuf = pytest.mark.skipif(
    importlib.util.find_spec("opentelemetry") is None or importlib.util.find_spec("opentelemetry.proto") is None,
    reason="opentelemetry-proto is not available in this environment",
)


@requires_unix_socket
@pytest.mark.subprocess(
    env={
        "OTEL_TRACES_EXPORTER": "otlp",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "grpc",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "unix:///dev/otel-grpc.sock",
    }
)
def test_otlp_grpc_unix_endpoint_does_not_prevent_import():
    import ddtrace

    assert ddtrace.__version__


@requires_unix_socket
@requires_grpc_test_server
@pytest.mark.subprocess(
    env={
        "OTEL_TRACES_EXPORTER": "otlp",
        "DD_TRACE_SAMPLE_RATE": "1",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": None,
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:1",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": None,
    },
    parametrize={"_TEST_OTLP_CONFIGURATION": ["global", "signal-overrides-global"]},
)
def test_otlp_traces_sent_via_grpc_unix_socket():
    import os
    import tempfile

    from tests.opentelemetry.utils import capture_otlp_traces

    with tempfile.TemporaryDirectory() as directory:
        socket_path = directory + "/otel.sock"
        endpoint_name = (
            "OTEL_EXPORTER_OTLP_ENDPOINT"
            if os.environ["_TEST_OTLP_CONFIGURATION"] == "global"
            else "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"
        )
        os.environ[endpoint_name] = "unix://" + socket_path

        with capture_otlp_traces("grpc", port="unix:" + socket_path) as requests:
            from ddtrace.trace import tracer

            with tracer.trace("unix-grpc-span", service="test-svc"):
                pass
            tracer.flush()

        spans = [
            span
            for request in requests
            for resource_spans in request.resource_spans
            for scope_spans in resource_spans.scope_spans
            for span in scope_spans.spans
        ]
        assert {span.name for span in spans} == {"unix-grpc-span"}


@requires_unix_socket
@pytest.mark.subprocess(
    env={
        "OTEL_TRACES_EXPORTER": "otlp",
        "DD_TRACE_SAMPLE_RATE": "1",
        "OTEL_TRACES_SPAN_METRICS_ENABLED": "true",
        "_DD_TRACE_METRICS_OTEL_FLUSH_INTERVAL": "1000",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:1",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": None,
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": None,
    },
    parametrize={
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": ["http/json", "http/protobuf"],
        "_TEST_OTLP_CONFIGURATION": ["global", "signal-overrides-global"],
    },
)
def test_otlp_traces_and_trace_metrics_sent_via_http_unix_socket():
    import json
    import os
    import tempfile
    import time

    from tests.opentelemetry.utils import _capture_http_requests

    with tempfile.TemporaryDirectory() as directory:
        socket_path = directory + "/otel.sock"
        endpoint = "unix://" + socket_path
        if os.environ["_TEST_OTLP_CONFIGURATION"] == "global":
            os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = endpoint
        else:
            os.environ["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = endpoint
            os.environ["OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"] = endpoint

        with _capture_http_requests(socket_path, include_headers=True) as requests:
            from ddtrace.trace import tracer

            with tracer.trace("unix-http-span"):
                pass
            tracer.flush()
            deadline = time.monotonic() + 15
            while not any(path == "/v1/metrics" for path, _, _ in requests) and time.monotonic() < deadline:
                time.sleep(0.05)
            tracer.shutdown()

        trace_bodies = [body for path, _, body in requests if path == "/v1/traces"]
        assert trace_bodies, requests
        assert b"unix-http-span" in trace_bodies[0]
        metrics = [json.loads(body) for path, _, body in requests if path == "/v1/metrics"]
        assert metrics, requests
        assert (
            metrics[0]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]["name"]
            == "traces.span.sdk.metrics.duration"
        )


@pytest.mark.subprocess(
    env={
        "OTEL_TRACES_EXPORTER": "otlp",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/json",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": f"http://127.0.0.1:{worker_port(14318)}/v1/traces",
        "DD_TRACE_SAMPLE_RATE": "1",
        "DD_TAGS": "team:core,region:us1,workers:7",
    },
    parametrize={
        "DD_TRACE_OTEL_SEMANTICS_ENABLED": ["true", "false"],
        "_DD_TRACE_NATIVE_BUFFER_ENABLED": ["false", "true"],
    },
)
def test_otlp_resource_attributes():
    import json

    from ddtrace.trace import tracer
    from tests.opentelemetry.utils import _capture_http_requests

    with _capture_http_requests(port=14318) as requests:
        with tracer.trace("root") as root:
            assert root.get_tag("team") == "core"
            with tracer.trace("child") as child:
                child.set_tag("region", "eu1")
                child._set_attribute("workers", 7)
        tracer.flush()
        tracer.set_tags({"team": "updated", "workers": 8, 1: "invalid-key"})
        tracer.configure(trace_processors=[])
        with tracer.trace("updated"):
            pass
        tracer.flush()

    assert len(requests) == 2
    [resource_spans] = json.loads(requests[0])["resourceSpans"]
    resource = {a["key"]: a["value"] for a in resource_spans["resource"]["attributes"]}
    spans = {
        span["name"]: {a["key"]: a["value"] for a in span["attributes"]}
        for scope in resource_spans["scopeSpans"]
        for span in scope["spans"]
    }
    assert resource["team"] == {"stringValue": "core"}
    assert resource["workers"] == {"stringValue": "7"}
    assert all("team" not in attributes for attributes in spans.values())
    assert "workers" not in spans["root"]
    assert spans["child"]["workers"] == {"intValue": "7"}
    assert spans["root"]["region"] == {"stringValue": "us1"}
    assert spans["child"]["region"] == {"stringValue": "eu1"}
    [updated] = json.loads(requests[1])["resourceSpans"]
    attributes = {a["key"]: a["value"] for a in updated["resource"]["attributes"]}
    assert attributes["team"] == {"stringValue": "updated"}
    assert "workers" not in attributes
    span_attributes = {a["key"]: a["value"] for a in updated["scopeSpans"][0]["spans"][0]["attributes"]}
    assert span_attributes["workers"] == {"intValue": "8"}


@requires_grpc_test_server
@pytest.mark.subprocess(
    env={
        "OTEL_TRACES_EXPORTER": "otlp",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "grpc",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": f"http://127.0.0.1:{worker_port(4317)}",
        "DD_TRACE_SAMPLE_RATE": "1",
    }
)
def test_otlp_traces_sent_via_grpc():
    from tests.opentelemetry.utils import capture_otlp_traces

    with capture_otlp_traces("grpc") as requests:
        from ddtrace.trace import tracer

        with tracer.trace("test-span", service="test-svc"):
            with tracer.trace("test-child", service="test-svc"):
                pass
        tracer.flush()

    spans = [
        span
        for request in requests
        for resource_spans in request.resource_spans
        for scope_spans in resource_spans.scope_spans
        for span in scope_spans.spans
    ]
    assert {span.name for span in spans} == {"test-span", "test-child"}


@requires_grpc_test_server
@pytest.mark.subprocess(
    env={
        "OTEL_TRACES_EXPORTER": "otlp",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc",
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS": "X-Test-Header=value",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": f"http://127.0.0.1:{worker_port(4317)}",
        "DD_TRACE_SAMPLE_RATE": "1",
    }
)
def test_otlp_traces_sent_via_grpc_with_global_protocol():
    from tests.opentelemetry.utils import capture_otlp_traces

    with capture_otlp_traces("grpc") as requests:
        from ddtrace.trace import tracer

        with tracer.trace("global-grpc-span", service="test-svc"):
            pass
        tracer.flush()

    spans = [
        span
        for request in requests
        for resource_spans in request.resource_spans
        for scope_spans in resource_spans.scope_spans
        for span in scope_spans.spans
    ]
    assert {span.name for span in spans} == {"global-grpc-span"}


@pytest.mark.subprocess(
    env={
        "OTEL_TRACES_EXPORTER": "otlp",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/json",
        "DD_TRACE_128_BIT_TRACEID_GENERATION_ENABLED": "true",
        "DD_TRACE_SAMPLE_RATE": "1",
    }
)
def test_otlp_traces_sent_via_http():
    """With OTEL_EXPORTER_OTLP_TRACES_PROTOCOL=http/json, traces are exported as OTLP JSON."""
    import json
    import os

    from tests.opentelemetry.utils import _capture_http_requests

    with _capture_http_requests(0, include_headers=True) as received:
        os.environ["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = f"http://127.0.0.1:{received.port}/v1/traces"

        from ddtrace.trace import tracer

        with tracer.trace("test-span", service="test-svc"):
            with tracer.trace("test-child", service="test-svc"):
                pass

        from ddtrace.trace import Context

        inherited_context = Context(
            trace_id=0xFFF972474538EFFF,
            span_id=1,
            sampling_priority=2,
            meta={"tracestate": ("dd=s:2;t.dm:-3,ot=rv:ef284ace7a91e1;th:e6666666666668,future=value")},
        )
        with tracer.start_span("inherited-span", child_of=inherited_context, service="test-svc"):
            pass

        tracer.flush()

    assert received, "No OTLP payload received by mock server"
    path, headers, body = received[0]
    content_type = headers.get("Content-Type", headers.get("content-type", ""))
    assert path == "/v1/traces", f"Unexpected path: {path}"
    assert "json" in content_type, f"Expected JSON content type, got: {content_type}"
    payload = json.loads(body)
    assert "resourceSpans" in payload, f"Missing resourceSpans in payload: {payload}"
    resource_spans = payload["resourceSpans"]
    assert len(resource_spans) >= 1
    scope_spans = resource_spans[0]["scopeSpans"]
    assert len(scope_spans) >= 1
    spans = scope_spans[0]["spans"]
    spans_by_name = {span["name"]: span for span in spans}
    assert {"test-span", "test-child", "inherited-span"} <= spans_by_name.keys()

    for name in ("test-span", "test-child"):
        span = spans_by_name[name]
        assert span["flags"] == 1
        assert "ot=rv:" in span["traceState"]
        assert ";th:0" in span["traceState"]
        assert "p:{}".format(span["spanId"].lower()) in span["traceState"]

    inherited_span = spans_by_name["inherited-span"]
    assert inherited_span["flags"] == 1
    assert "ot=rv:ef284ace7a91e1;th:e6666666666668" in inherited_span["traceState"]
    assert "future=value" in inherited_span["traceState"]


@pytest.mark.subprocess(
    env={
        "OTEL_TRACES_EXPORTER": "otlp",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/json",
        "OTEL_TRACES_SPAN_METRICS_ENABLED": "true",
        # Note: OTEL_EXPORTER_OTLP_METRICS_PROTOCOL is intentionally NOT set. The native
        # trace-metrics exporter is HTTP/JSON only and derives an HTTP /v1/metrics endpoint
        # regardless of the configured metrics protocol.
        "DD_SERVICE": "test-svc",
    },
    parametrize={
        "DD_TRACE_STATS_COMPUTATION_ENABLED": ["false", "true"],
        "DD_METRICS_OTEL_ENABLED": ["false", "true"],
    },
)
def test_otlp_trace_metrics_exported_via_http():
    """End-to-end: libdatadog computes span stats and exports the traces.span.sdk.metrics.duration histogram.

    Stats computation, OTLP encoding and export all happen natively in libdatadog; dd-trace-py only
    supplies the OTLP metrics endpoint to the NativeWriter. The native stats worker flushes the
    concentrator on its periodic tick and POSTs the histogram to the OTLP /v1/metrics endpoint.
    Service identity is reported as resource attributes; a span whose service differs from the
    configured default additionally carries service.name on its data point.
    """
    import json
    import os
    import time

    from tests.opentelemetry.utils import _capture_http_requests

    with _capture_http_requests(0, include_headers=True) as received:
        os.environ["OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"] = f"http://127.0.0.1:{received.port}/v1/metrics"
        os.environ["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = f"http://127.0.0.1:{received.port}/v1/traces"
        os.environ["_DD_TRACE_METRICS_OTEL_FLUSH_INTERVAL"] = "1000"

        from ddtrace.trace import tracer

        with tracer.trace("test-span", service="test-svc"):
            pass

        # flush() sends the trace and feeds the native concentrator. The native stats worker then
        # flushes the aged-out bucket on its periodic tick and exports it to /v1/metrics.
        tracer.flush()

        metrics_payload = None
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            metrics_payload = next((request for request in received if request[0] == "/v1/metrics"), None)
            if metrics_payload is not None:
                break
            time.sleep(0.01)

        # Drain and stop the native exporter while its local endpoint is still available.
        tracer.shutdown()

    assert metrics_payload is not None, "No OTLP metrics payload received by mock server"
    _, headers, body = metrics_payload
    content_type = headers.get("Content-Type", headers.get("content-type", ""))
    assert "json" in content_type, f"Expected JSON content type, got: {content_type}"
    payload = json.loads(body)
    resource_metrics = payload["resourceMetrics"][0]
    scope_metrics = resource_metrics["scopeMetrics"][0]
    metric = scope_metrics["metrics"][0]
    assert metric["name"] == "traces.span.sdk.metrics.duration"
    # No InstrumentationScope is emitted (redundant with the resource's telemetry.sdk.* attributes).
    assert "scope" not in scope_metrics
    # Service identity lives on the resource.
    resource_attrs = {a["key"]: a["value"] for a in resource_metrics["resource"]["attributes"]}
    assert resource_attrs["service.name"]["stringValue"] == "test-svc"
    assert metric["histogram"]["dataPoints"], "No data points in exported histogram"


@pytest.mark.subprocess(
    env={
        "OTEL_TRACES_EXPORTER": "otlp",
        "DD_TRACE_128_BIT_TRACEID_GENERATION_ENABLED": "true",
        "DD_TRACE_SAMPLE_RATE": "1",
    }
)
def test_otlp_traces_sent_via_http_protobuf_default():
    """With no protocol configured, OTLP traces default to http/protobuf on the HTTP endpoint."""
    import os

    from tests.opentelemetry.utils import _capture_http_requests

    with _capture_http_requests(0, include_headers=True) as received:
        os.environ["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = f"http://127.0.0.1:{received.port}/v1/traces"

        from ddtrace.trace import tracer

        with tracer.trace("test-span", service="test-svc"):
            pass

        tracer.flush()

    assert received, "No OTLP payload received by mock server"
    path, headers, body = received[0]
    content_type = headers.get("Content-Type", headers.get("content-type", ""))
    assert path == "/v1/traces", f"Unexpected path: {path}"
    assert "protobuf" in content_type, f"Expected protobuf content type, got: {content_type}"
    # Decode-free protobuf checks (opentelemetry-proto isn't a dependency of this venv): an OTLP
    # ExportTraceServiceRequest starts with field 1 (resource_spans), wire type 2 -> byte 0x0a, and
    # the span name is a UTF-8 string field whose bytes appear verbatim in the encoded payload.
    assert body, "Empty protobuf body"
    assert body[0] == 0x0A, f"Body is not an OTLP protobuf payload: {body[:8]!r}"
    assert b"test-span" in body, "Span name not found in protobuf payload"


@requires_otlp_protobuf
@pytest.mark.subprocess(
    env={
        "OTEL_TRACES_EXPORTER": "otlp",
        "DD_TRACE_SAMPLING_RULES": "[]",
        "DD_TRACE_RATE_LIMIT": "100",
        "DD_TRACE_ENABLED": None,
        "OTEL_SDK_DISABLED": None,
        "DD_TRACE_AGENT_PROTOCOL_VERSION": None,
        "DD_TRACE_API_VERSION": None,
    },
    parametrize={
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": ["http/protobuf", pytest.param("grpc", marks=requires_grpc_test_server)],
        "_DD_TRACE_NATIVE_BUFFER_ENABLED": ["false", "true"],
    },
)
def test_otlp_meta_struct_export():
    import os

    from tests.opentelemetry.utils import capture_otlp_traces

    protocol = os.environ["OTEL_EXPORTER_OTLP_TRACES_PROTOCOL"]
    with capture_otlp_traces(protocol, port=0) as requests:
        # Set the endpoint before importing ddtrace, when it reads the exporter configuration.
        path = "/v1/traces" if protocol == "http/protobuf" else ""
        os.environ["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = f"http://127.0.0.1:{requests.port}{path}"

        from ddtrace.trace import tracer

        native_buffer_requested = os.environ["_DD_TRACE_NATIVE_BUFFER_ENABLED"] == "true"
        expected_writer = "NativeTraceBuffer" if native_buffer_requested else "NativeWriter"
        assert type(tracer._span_aggregator.writer).__name__ == expected_writer

        # The exporter must preserve opaque bytes, even if they are not valid MessagePack.
        payload = b"\xc1\x00\xff"
        with tracer.trace("meta-struct-span") as span:
            span._set_meta_struct("ms.test", payload)
        tracer.flush()
        # The periodic writer may still be sending after flush returns.
        tracer.shutdown()

    [exported_span] = (
        span
        for request in requests
        for resource_spans in request.resource_spans
        for scope_spans in resource_spans.scope_spans
        for span in scope_spans.spans
    )
    assert exported_span.name == "meta-struct-span"
    [attribute] = (attribute for attribute in exported_span.attributes if attribute.key == "ms.test")
    assert attribute.value.WhichOneof("value") == "bytes_value"
    assert attribute.value.bytes_value == payload

import json
import os

import pytest

from ddtrace import config
from ddtrace._trace.http_client_resource import client_resource_name
from ddtrace._trace.http_client_resource import quantize_path
from ddtrace._trace.http_client_resource import quantized_client_resource
from ddtrace._trace.http_client_resource import strip_query_and_fragment
from ddtrace.contrib._events.http_client import HttpClientRequestEvent
from ddtrace.internal.settings.integration import IntegrationConfig
from tests.utils import override_global_config


# Each vector holds the result the Node.js tracer returns for the same input. "quantize_path" vectors call
# quantize_path, "client_resource" vectors call client_resource_name, and "http_plugin" vectors take a raw
# request target that can carry a query string or fragment, as integrations pass it.
with open(os.path.join(os.path.dirname(__file__), "fixtures", "http_client_resource_vectors.json")) as f:
    VECTORS = json.load(f)


def _vector_id(vector):
    return "%s-%s-%r" % (vector["kind"], vector["method"], vector["input"])


@pytest.mark.parametrize("vector", VECTORS, ids=_vector_id)
def test_vectors(vector):
    kind, method, target = vector["kind"], vector["method"], vector["input"]
    if kind == "quantize_path":
        assert quantize_path(target) == vector["expected"]
    elif kind == "client_resource":
        assert client_resource_name(method, target, True) == vector["expected"]
    else:
        assert quantized_client_resource(method, target) == vector["expected"]


@pytest.mark.parametrize("vector", VECTORS, ids=_vector_id)
def test_quantize_path_is_idempotent(vector):
    once = quantize_path(vector["input"])
    assert quantize_path(once) == once


def test_disabled_returns_method():
    assert client_resource_name("GET", "/users/123", False) == "GET"


@pytest.mark.parametrize(
    "target,expected",
    [
        ("/a?b#c", "/a"),
        ("/a#b?c", "/a"),
        ("/a", "/a"),
        ("?x", ""),
        ("", ""),
    ],
)
def test_strip_query_and_fragment(target, expected):
    assert strip_query_and_fragment(target) == expected


@pytest.mark.parametrize(
    "method,target,expected",
    [
        ("get", "/users/123?token=secret", "GET /users/*"),
        (None, "/users/123", "GET /users/*"),
        (b"POST", b"/users/123", "POST /users/*"),
        ("GET", None, "GET /"),
        ("GET", "https://user:pass@example.com:8443/files/a%2Fb#frag", "GET /files/*"),
        ("connect", "example.com:443", "CONNECT"),
        ("OPTIONS", "*", "OPTIONS *"),
    ],
)
def test_quantized_client_resource(method, target, expected):
    assert quantized_client_resource(method, target) == expected


def _event(method="GET", url="http://localhost:8080/users/123?token=secret", resource=None):
    return HttpClientRequestEvent(
        http_operation="http.request",
        component="test",
        integration_config=IntegrationConfig(config, "test"),
        request_method=method,
        request_url=url,
        request_headers={},
        resource=resource,
    )


def test_event_resource_unchanged_by_default():
    assert _event().resource is None
    assert _event(resource="GET /users/123").resource == "GET /users/123"


def test_event_resource_quantized_when_enabled():
    with override_global_config(dict(_http_client_resource_name_quantize=True)):
        assert _event().resource == "GET /users/*"
        assert _event(method="post", url="http://localhost/v2/orders/42#x").resource == "POST /v2/orders/*"
        # An integration-provided resource such as requests' "METHOD path" is quantized too.
        assert _event(resource="GET /users/123").resource == "GET /users/*"


def test_event_resource_not_quantized_with_otel_semantics():
    with override_global_config(dict(_http_client_resource_name_quantize=True, _otel_trace_semantics_enabled=True)):
        assert _event().resource is None
        assert _event(resource="GET /users/123").resource == "GET /users/123"


@pytest.mark.subprocess(env=dict(DD_TRACE_HTTP_CLIENT_RESOURCE_NAME_QUANTIZE=None))
def test_config_default():
    from ddtrace import config

    assert config._http_client_resource_name_quantize is False


@pytest.mark.parametrize("value,expected", [("true", True), ("1", True), ("false", False), ("0", False)])
def test_config_from_env(value, expected, run_python_code_in_subprocess):
    env = os.environ.copy()
    env["DD_TRACE_HTTP_CLIENT_RESOURCE_NAME_QUANTIZE"] = value
    out, err, status, _ = run_python_code_in_subprocess(
        "from ddtrace import config; print(config._http_client_resource_name_quantize)", env=env
    )
    assert status == 0, err
    assert out.decode().strip() == str(expected)


_QUANTIZE_SUBPROCESS_ENV = {"DD_TRACE_HTTP_CLIENT_RESOURCE_NAME_QUANTIZE": "true"}


def _emit_client_span():
    from ddtrace.internal import core
    from ddtrace.internal.span_bus import span_from_context

    with core.context_with_event(_event(url="http://host/actual/path/42?q=1")) as ctx:
        span = span_from_context(ctx)
    return span


@pytest.mark.subprocess(env=_QUANTIZE_SUBPROCESS_ENV, err=None)
def test_span_resource_is_quantized_through_the_subscriber():
    from tests.tracer.test_http_client_resource import _emit_client_span

    assert _emit_client_span().resource == "GET /actual/path/*"


@pytest.mark.subprocess(env=_QUANTIZE_SUBPROCESS_ENV, err=None)
def test_span_start_processor_resource_is_preserved():
    from ddtrace._trace.processor import SpanProcessor
    from tests.tracer.test_http_client_resource import _emit_client_span

    class SetResourceAtStart(SpanProcessor):
        def on_span_start(self, span):
            span.resource = "processor-owned"

        def on_span_finish(self, span):
            pass

    processor = SetResourceAtStart()
    processor.register()
    try:
        assert _emit_client_span().resource == "processor-owned"
    finally:
        processor.unregister()


@pytest.mark.subprocess(
    env={
        **_QUANTIZE_SUBPROCESS_ENV,
        "DD_TRACE_SAMPLING_RULES": '[{"resource": "GET /actual/path/*", "sample_rate": 0.0}]',
    },
    err=None,
)
def test_a_sampling_rule_matches_the_quantized_resource():
    from ddtrace.constants import USER_REJECT
    from tests.tracer.test_http_client_resource import _emit_client_span

    span = _emit_client_span()
    assert span.resource == "GET /actual/path/*"
    assert span.context.sampling_priority == USER_REJECT


@pytest.mark.subprocess(
    env={**_QUANTIZE_SUBPROCESS_ENV, "DD_TRACE_OTEL_SEMANTICS_ENABLED": "true"},
    err=None,
)
def test_otel_semantics_resource_wins():
    from tests.tracer.test_http_client_resource import _emit_client_span

    assert _emit_client_span().resource == "GET"

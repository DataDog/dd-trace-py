from types import SimpleNamespace
from unittest import mock

import pytest

from ddtrace import config
from ddtrace.appsec._contrib.fastapi import _asgi_make_block_content
from ddtrace.appsec._contrib.flask import _on_wsgi_block_served
from ddtrace.appsec._utils import Block_config
from ddtrace.contrib._events.wsgi import WSGIRequestEvent
from ddtrace.ext import SpanTypes
from ddtrace.ext import http
from ddtrace.ext import net
from ddtrace.internal import core
from ddtrace.internal.otel_semantics import http as otel_http
from ddtrace.trace import Span
from ddtrace.trace import tracer
from tests.utils import override_global_config
from tests.utils import override_http_config


_URL = "http://localhost/blocked"
_QUERY = "a=b"
_USER_AGENT = "block-test/1.0"
_HEADERS = {"user-agent": _USER_AGENT}
_ENVIRON = {"REQUEST_METHOD": "GET", "QUERY_STRING": _QUERY}

_DATADOG_KEYS = (http.STATUS_CODE, http.METHOD, http.URL, http.QUERY_STRING, http.USER_AGENT)
_OTEL_KEYS = (
    otel_http.RESPONSE_STATUS_CODE,
    otel_http.REQUEST_METHOD,
    otel_http.URL_PATH,
    otel_http.URL_SCHEME,
    otel_http.URL_QUERY,
    otel_http.USER_AGENT_ORIGINAL,
)
# Block paths must not resolve client IPs or store referrer/security headers; those tags were
# never written by them before OTel semantics were introduced.
_NEVER_SET_KEYS = (
    http.CLIENT_IP,
    "network.client.ip",
    http.REFERRER_HOSTNAME,
    otel_http.CLIENT_ADDRESS,
    "network.peer.address",
)


def _new_span() -> Span:
    return tracer.start_span("block.test", span_type=SpanTypes.WEB, activate=False)


def _assert_block_tags(span: Span, otel_enabled: bool) -> None:
    for key in _NEVER_SET_KEYS:
        assert span.get_tag(key) is None, key

    if otel_enabled:
        assert span.get_metric(otel_http.RESPONSE_STATUS_CODE) == 403
        assert span.get_tag(otel_http.REQUEST_METHOD) == "GET"
        assert span.get_tag(otel_http.URL_PATH) == "/blocked"
        assert span.get_tag(otel_http.URL_SCHEME) == "http"
        assert span.get_tag(net.SERVER_ADDRESS) == "localhost"
        assert span.get_metric(otel_http.SERVER_PORT) == 80
        assert span.get_tag(otel_http.URL_QUERY) == _QUERY
        assert span.get_tag(otel_http.USER_AGENT_ORIGINAL) == _USER_AGENT
        for key in _DATADOG_KEYS:
            assert span.get_tag(key) is None, key
    else:
        assert span.get_tag(http.STATUS_CODE) == "403"
        assert span.get_tag(http.METHOD) == "GET"
        assert str(span.get_tag(http.URL)).startswith(_URL)
        assert span.get_tag(http.QUERY_STRING) == _QUERY
        assert span.get_tag(http.USER_AGENT) == _USER_AGENT
        for key in _OTEL_KEYS:
            assert span.get_tag(key) is None, key


@pytest.mark.parametrize("otel_enabled", [False, True])
def test_wsgi_block_content_tags(otel_enabled):
    span = _new_span()
    middleware = SimpleNamespace(_config=config.flask)
    # The WSGI middleware passes its request context, whose event carries the headers.
    event = WSGIRequestEvent(
        component="flask",
        integration_config=config.flask,
        http_operation="flask.request",
        request_method="",
        request_url="",
        request_headers=_HEADERS,
        headers_case_sensitive=True,
        query=None,
    )
    ctx = core.ExecutionContext(event.event_name, event=event, middleware=middleware, req_span=span, environ=_ENVIRON)
    with (
        override_global_config(dict(_otel_trace_semantics_enabled=otel_enabled)),
        override_http_config("flask", {"trace_query_string": True}),
    ):
        _on_wsgi_block_served(ctx, lambda environ: _URL, "403 Forbidden", [("content-type", "text/html")])

    _assert_block_tags(span, otel_enabled)


@pytest.mark.parametrize("otel_enabled", [False, True])
def test_asgi_block_content_tags(otel_enabled):
    span = _new_span()
    middleware = SimpleNamespace(_config=config.fastapi, integration_config=config.fastapi)
    items = {"middleware": middleware, "req_span": span, "headers": _HEADERS, "environ": _ENVIRON}
    ctx = mock.Mock(get_item=items.get)
    with (
        override_global_config(dict(_otel_trace_semantics_enabled=otel_enabled)),
        override_http_config("fastapi", {"trace_query_string": True}),
    ):
        status, headers, content = _asgi_make_block_content(ctx, _URL, Block_config())

    assert status == 403
    # ASGI requires lowercase names, which a middleware relies on to replace a header.
    assert dict(headers)[b"content-length"] == str(len(content)).encode()
    assert all(name == name.lower() for name, _ in headers)
    _assert_block_tags(span, otel_enabled)

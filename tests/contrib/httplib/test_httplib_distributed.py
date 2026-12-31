# Standard library
import contextlib
import http.client as httplib
from unittest import mock

import wrapt

# Project
from ddtrace._trace.span import _get_64_highest_order_bits_as_hex
from ddtrace._trace.subscribers.http_client import _http_propagation_suppressed
from tests.utils import TracerTestCase

from .test_httplib import SOCKET
from .test_httplib import HTTPLibBaseMixin


class TestHTTPLibDistributed(HTTPLibBaseMixin, TracerTestCase):
    def setUp(self):
        super().setUp()
        self.httplib_request = b""

    def send(self, func, instance, args, kwargs):
        self.httplib_request += args[0]
        return func(*args, **kwargs)

    def headers_here(self, tracer, root_span):
        assert b"x-datadog-trace-id" in self.httplib_request
        assert b"x-datadog-parent-id" in self.httplib_request
        httplib_request_str = self.httplib_request.decode()
        assert str(root_span._trace_id_64bits) in httplib_request_str
        assert _get_64_highest_order_bits_as_hex(root_span.trace_id) in httplib_request_str
        return True

    def headers_not_here(self, tracer):
        assert b"x-datadog-trace-id" not in self.httplib_request
        assert b"x-datadog-parent-id" not in self.httplib_request
        return True

    def get_http_connection(self, *args, **kwargs):
        conn = httplib.HTTPConnection(*args, **kwargs)
        return conn

    def request(self, conn=None):
        conn = conn or self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            conn.send = wrapt.FunctionWrapper(conn.send, self.send)
            conn.request("POST", "/status/200", body="key=value")
            conn.getresponse()

    def check_enabled(self):
        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        assert self.headers_here(self.tracer, span)

    def check_disabled(self):
        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        assert self.headers_not_here(self.tracer)

    def test_propagation(self):
        with self.override_config("httplib", dict(distributed_tracing=True)):
            self.request()
        self.check_enabled()

    def test_propagation_disabled(self):
        with self.override_config("httplib", dict(distributed_tracing=False)):
            self.request()
        self.check_disabled()

    def test_propagation_when_suppressed_by_the_library_above(self):
        # requests and botocore suppress the injection of the clients they use, but not that of http.client.
        token = _http_propagation_suppressed.set(True)
        try:
            self.request()
        finally:
            _http_propagation_suppressed.reset(token)
        self.check_enabled()

    def test_otel_resource_set_before_header_injection(self):
        # Sampling is decided when headers are injected, so sampling rules matching on
        # resource must already see the OTel resource at that point.
        seen = []

        def record_inject(span_context, headers, *args, **kwargs):
            span = self.tracer.current_span()
            seen.append((span.resource, span.get_tag("http.request.method")))

        with (
            self.override_global_config(dict(_otel_trace_semantics_enabled=True)),
            mock.patch("ddtrace._trace.subscribers.http_client.HTTPPropagator.inject", side_effect=record_inject),
            self.override_config("httplib", dict(distributed_tracing=True)),
        ):
            for method in ("GET", "BREW"):
                conn = self.get_http_connection(SOCKET)
                conn.send = lambda data: None
                with contextlib.closing(conn):
                    conn.request(method, "/status/200")

        assert seen == [("GET", "GET"), ("HTTP", "_OTHER")]

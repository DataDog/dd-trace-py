import contextlib
import http.client as httplib
import io
import socket
import sys
from unittest import mock
from urllib.request import Request
from urllib.request import build_opener
from urllib.request import urlopen

import pytest
import wrapt

from ddtrace import config
from ddtrace._trace.processor import SpanProcessor
from ddtrace.contrib.internal.httplib.patch import patch
from ddtrace.contrib.internal.httplib.patch import unpatch
from ddtrace.ext import http
from ddtrace.internal.constants import _HTTPLIB_NO_TRACE_REQUEST
from ddtrace.internal.schema.default import DEFAULT_SPAN_SERVICE_NAME
from tests.utils import TracerTestCase
from tests.utils import assert_span_http_status_code
from tests.utils import override_global_tracer


# socket name comes from https://english.stackexchange.com/a/44048
SOCKET = "localhost:8001"
URL_200 = f"http://{SOCKET}/status/200"
URL_500 = f"http://{SOCKET}/status/500"
URL_404 = f"http://{SOCKET}/status/404"


class HTTPLibBaseMixin:
    SPAN_NAME = "http.client.request"

    def to_str(self, value):
        return value.decode("utf-8")

    def setUp(self):
        super().setUp()

        patch()

    def tearDown(self):
        unpatch()

        super().tearDown()


# Main test cases for httplib/http.client and urllib2/urllib.request
class HTTPLibTestCase(HTTPLibBaseMixin, TracerTestCase):
    SPAN_NAME = "http.client.request"

    def to_str(self, value):
        """Helper method to decode a string or byte object to a string"""
        return value.decode("utf-8")

    def get_http_connection(self, *args, **kwargs):
        conn = httplib.HTTPConnection(*args, **kwargs)
        return conn

    def get_https_connection(self, *args, **kwargs):
        conn = httplib.HTTPSConnection(*args, **kwargs)
        return conn

    @contextlib.contextmanager
    def https_over_plain_tcp(self):
        """Send HTTPSConnection traffic to the local plain-HTTP httpbin.

        The integration derives the https scheme from the connection class, not from TLS, so
        skipping the handshake keeps the test off third-party hosts, which can stall the job.
        """
        with mock.patch.object(httplib.HTTPSConnection, "connect", httplib.HTTPConnection.connect):
            yield

    def test_patch(self):
        """
        When patching httplib
            we patch the correct module/methods
        """
        self.assertIsInstance(httplib.HTTPConnection.__init__, wrapt.BoundFunctionWrapper)
        self.assertIsInstance(httplib.HTTPConnection.request, wrapt.BoundFunctionWrapper)
        self.assertIsInstance(httplib.HTTPConnection.getresponse, wrapt.BoundFunctionWrapper)

    def test_unpatch(self):
        """
        When unpatching httplib
            we restore the correct module/methods
        """
        original_init = httplib.HTTPConnection.__init__.__wrapped__
        original_request = httplib.HTTPConnection.request.__wrapped__
        original_getresponse = httplib.HTTPConnection.getresponse.__wrapped__
        unpatch()

        self.assertEqual(httplib.HTTPConnection.__init__, original_init)
        self.assertEqual(httplib.HTTPConnection.request, original_request)
        self.assertEqual(httplib.HTTPConnection.getresponse, original_getresponse)

    def _request_without_network(self, conn: httplib.HTTPConnection, direct: bool = False) -> bytes:
        sock = mock.Mock()
        sock.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        conn.sock = sock
        if direct:
            conn.putrequest("GET", "/")
            conn.endheaders()
        else:
            conn.request("GET", "/")
        response = conn.getresponse()
        assert response.status == 200
        assert response.read() == b""
        return b"".join(call.args[0] for call in sock.sendall.call_args_list)

    def test_connection_creation_controls_tracing_eligibility(self) -> None:
        class HTTPSubclass(httplib.HTTPConnection):
            pass

        class HTTPSSubclass(httplib.HTTPSConnection):
            pass

        for connection_class in (httplib.HTTPConnection, httplib.HTTPSConnection, HTTPSubclass, HTTPSSubclass):
            for direct in (False, True):
                with self.subTest(connection_class=connection_class, direct=direct):
                    unpatch()
                    raw = connection_class("example.com")
                    patch()
                    traced = connection_class("example.com")
                    with contextlib.closing(raw), contextlib.closing(traced):
                        raw_request = self._request_without_network(raw, direct=direct)
                        assert self.pop_spans() == []
                        assert b"x-datadog-trace-id:" not in raw_request.lower()
                        traced_request = self._request_without_network(traced, direct=direct)
                        spans = self.pop_spans()
                        assert len(spans) == 1
                        assert spans[0].name == self.SPAN_NAME
                        assert spans[0].duration is not None
                        assert_span_http_status_code(spans[0], 200)
                        if not direct:
                            assert b"x-datadog-trace-id:" in traced_request.lower()

    def test_connection_created_while_disabled_traces_after_enabling(self) -> None:
        self.tracer.enabled = False
        with contextlib.closing(self.get_http_connection("example.com")) as conn:
            raw_request = self._request_without_network(conn)
            assert self.pop_spans() == []
            assert b"x-datadog-trace-id:" not in raw_request.lower()
            self.tracer.enabled = True
            traced_request = self._request_without_network(conn)
            spans = self.pop_spans()
            assert len(spans) == 1
            assert spans[0].duration is not None
            assert b"x-datadog-trace-id:" in traced_request.lower()

    def test_connection_construction_resets_only_the_existing_service_name(self) -> None:
        for direct in (False, True):
            with self.subTest(direct=direct), self.override_config("httplib", dict(service_name="before-construction")):
                with contextlib.closing(self.get_http_connection("example.com")) as conn:
                    assert config.httplib.service_name is None
                    self._request_without_network(conn, direct=direct)
                    before = self.pop_spans()
                    assert len(before) == 1
                    assert before[0].service != "before-construction"
                    config.httplib.service_name = "after-construction"
                    self._request_without_network(conn, direct=direct)
                    after = self.pop_spans()
                    assert len(after) == 1
                    assert config.httplib.service_name == "after-construction"
                    assert after[0].service == before[0].service
                    assert after[0].service != "after-construction"

    def test_connection_eligibility_survives_unpatch_and_repatch(self) -> None:
        with contextlib.closing(self.get_http_connection("example.com")) as traced:
            self._request_without_network(traced)
            assert len(self.pop_spans()) == 1
            unpatch()
            self._request_without_network(traced)
            assert self.pop_spans() == []
            with contextlib.closing(self.get_http_connection("example.com")) as raw:
                patch()
                patch()
                self._request_without_network(raw)
                assert self.pop_spans() == []
                self._request_without_network(traced)
                assert len(self.pop_spans()) == 1

    def test_eligible_connection_still_honors_request_suppression(self) -> None:
        for suppress_agent in (False, True):
            with self.subTest(suppress_agent=suppress_agent):
                with contextlib.closing(self.get_http_connection("example.com")) as conn:
                    if not suppress_agent:
                        setattr(conn, _HTTPLIB_NO_TRACE_REQUEST, True)
                    agent_url = "http://example.com:80" if suppress_agent else "http://other.example.com:80"
                    with mock.patch.object(type(self.tracer), "agent_trace_url", new_callable=mock.PropertyMock) as url:
                        url.return_value = agent_url
                        request = self._request_without_network(conn)
                    assert self.pop_spans() == []
                    assert b"x-datadog-trace-id:" not in request.lower()

    def test_httplib_request_get_request_no_ddtrace(self):
        """
        When making a GET request via httplib.HTTPConnection.request
            while setting _dd_no_trace attr to True
                we do not capture any spans
        """
        self.tracer.enabled = True
        conn = self.get_http_connection(SOCKET)
        setattr(conn, _HTTPLIB_NO_TRACE_REQUEST, True)
        with contextlib.closing(conn):
            conn.request("GET", "/status/200")
            resp = conn.getresponse()
            self.assertEqual(self.to_str(resp.read()), "")
            self.assertEqual(resp.status, 200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 0)

    def test_httplib_request_get_request(self, query_string=""):
        """
        When making a GET request via httplib.HTTPConnection.request
            we return the original response
            we capture a span for the request
        """
        if query_string:
            fqs = "?" + query_string
        else:
            fqs = ""
        conn = self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            conn.request("GET", "/status/200" + fqs)
            resp = conn.getresponse()
            self.assertEqual(self.to_str(resp.read()), "")
            self.assertEqual(resp.status, 200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assert_is_not_measured(span)
        self.assertEqual(span.span_type, "http")
        self.assertEqual(span.service, "tests.contrib.httplib")
        self.assertEqual(span.name, self.SPAN_NAME)
        self.assertEqual(span.error, 0)
        assert span.get_tag("http.method") == "GET"
        assert span.get_tag("component") == "httplib"
        assert span.get_tag("span.kind") == "client"
        assert span.get_tag("out.host") == "localhost"
        assert span.get_tag("http.url") == URL_200 + fqs
        assert_span_http_status_code(span, 200)
        if config.httplib.trace_query_string:
            assert span.get_tag(http.QUERY_STRING) == query_string
        else:
            assert http.QUERY_STRING not in span.get_tags()

    def test_httplib_request_get_request_qs(self):
        with self.override_http_config("httplib", dict(trace_query_string=True)):
            return self.test_httplib_request_get_request("foo=bar")

    def test_resource_with_otel_semantics(self):
        conn = self.get_http_connection(SOCKET)
        with self.override_global_config(dict(_otel_trace_semantics_enabled=True)), contextlib.closing(conn):
            conn.request("GET", "/status/200")
            resp = conn.getresponse()
            resp.read()

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.resource, "GET")
        assert span.get_tag("http.request.method") == "GET"
        assert span.get_tag("url.full") == URL_200
        assert span.get_tag("http.method") is None
        assert span.get_tag("http.url") is None

    def test_resource_quantized_when_enabled(self):
        with self.override_global_config(dict(_http_client_resource_name_quantize=True)):
            # request() sets the resource, then calls putrequest()
            conn = self.get_http_connection(SOCKET)
            with contextlib.closing(conn):
                conn.request("get", "/status/200?token=secret#frag")
                conn.getresponse().read()
            # putrequest() alone, as urllib does
            with contextlib.closing(urlopen(f"http://{SOCKET}/anything/users/123")) as resp:
                resp.read()

        spans = self.pop_spans()
        self.assertEqual([span.resource for span in spans], ["GET /status/*", "GET /anything/users/*"])

    def test_resource_not_quantized_by_default(self):
        conn = self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            conn.request("GET", "/status/200")
            conn.getresponse().read()

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].resource, "http.client.request")

    def test_resource_quantize_with_otel_semantics(self):
        conn = self.get_http_connection(SOCKET)
        otel_and_quantize = dict(_http_client_resource_name_quantize=True, _otel_trace_semantics_enabled=True)
        with self.override_global_config(otel_and_quantize), contextlib.closing(conn):
            conn.request("GET", "/status/200")
            conn.getresponse().read()

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].resource, "GET")

    def test_resource_quantize_keeps_span_start_processor_resource(self):
        class SetResourceAtStart(SpanProcessor):
            def on_span_start(self, span):
                span.resource = "processor-owned"

            def on_span_finish(self, span):
                pass

        processor = SetResourceAtStart()
        processor.register()
        try:
            conn = self.get_http_connection(SOCKET)
            with self.override_global_config(dict(_http_client_resource_name_quantize=True)), contextlib.closing(conn):
                conn.request("GET", "/status/200")
                conn.getresponse().read()
        finally:
            processor.unregister()

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].resource, "processor-owned")

    def _putrequest_tags(self, conn, target):
        with self.override_global_config(dict(_otel_trace_semantics_enabled=True)):
            conn.putrequest("GET", target)
        span = conn._datadog_span
        tags = {**span.get_tags(), **span.get_metrics()}
        span.finish()
        return tags

    def test_otel_semantics_ipv6_host(self):
        tags = self._putrequest_tags(self.get_http_connection("[::1]"), "/x")
        assert tags["url.full"] == "http://[::1]/x"
        assert tags["server.address"] == "::1"
        assert tags["server.port"] == 80

    def test_otel_semantics_absolute_form_target(self):
        conn = self.get_http_connection("proxy.local", 3128)
        tags = self._putrequest_tags(conn, "http://origin.example/x")
        assert tags["url.full"] == "http://origin.example/x"
        assert tags["server.address"] == "origin.example"
        assert tags["server.port"] == 80

    def test_httplib_request_get_request_multiqs(self):
        with self.override_http_config("httplib", dict(trace_query_string=True)):
            return self.test_httplib_request_get_request("foo=bar&foo=baz&x=y")

    def test_httplib_request_get_request_https(self):
        """
        When making a GET request via httplib.HTTPConnection.request
            when making an HTTPS connection
                we return the original response
                we capture a span for the request
        """
        # TODO: figure out how to use https in our local httpbin container
        conn = self.get_https_connection(SOCKET)
        with self.https_over_plain_tcp(), contextlib.closing(conn):
            conn.request("GET", "/status/200")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assert_is_not_measured(span)
        self.assertEqual(span.span_type, "http")
        self.assertEqual(span.service, "tests.contrib.httplib")
        self.assertEqual(span.name, self.SPAN_NAME)
        self.assertEqual(span.error, 0)
        assert span.get_tag("http.method") == "GET"
        assert span.get_tag("component") == "httplib"
        assert span.get_tag("span.kind") == "client"
        assert span.get_tag("out.host") == "localhost"
        assert_span_http_status_code(span, 200)
        assert span.get_tag("http.url") == f"https://{SOCKET}/status/200"

    def test_httplib_request_post_request(self):
        """
        When making a POST request via httplib.HTTPConnection.request
            we return the original response
            we capture a span for the request
        """
        conn = self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            conn.request("POST", "/status/200", body="key=value")
            resp = conn.getresponse()
            self.assertEqual(self.to_str(resp.read()), "")
            self.assertEqual(resp.status, 200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assert_is_not_measured(span)
        self.assertEqual(span.span_type, "http")
        self.assertEqual(span.service, "tests.contrib.httplib")
        self.assertEqual(span.name, self.SPAN_NAME)
        self.assertEqual(span.error, 0)
        assert span.get_tag("http.method") == "POST"
        assert span.get_tag("component") == "httplib"
        assert span.get_tag("span.kind") == "client"
        assert span.get_tag("out.host") == "localhost"
        assert_span_http_status_code(span, 200)
        assert span.get_tag("http.url") == URL_200

    def test_httplib_request_get_request_query_string(self):
        """
        When making a GET request with a query string via httplib.HTTPConnection.request
            we capture the all of the url in the span except for the query string
        """
        qs = "?key=value&key2=value2"
        conn = self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            conn.request("GET", "/status/200" + qs)
            resp = conn.getresponse()
            self.assertEqual(self.to_str(resp.read()), "")
            self.assertEqual(resp.status, 200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assert_is_not_measured(span)
        self.assertEqual(span.span_type, "http")
        self.assertEqual(span.service, "tests.contrib.httplib")
        self.assertEqual(span.name, self.SPAN_NAME)
        self.assertEqual(span.error, 0)
        assert span.get_tag("http.method") == "GET"
        assert span.get_tag("component") == "httplib"
        assert span.get_tag("span.kind") == "client"
        assert span.get_tag("out.host") == "localhost"
        assert_span_http_status_code(span, 200)
        assert span.get_tag("http.url") == URL_200 + qs

    def test_httplib_request_500_request(self):
        """
        When making a GET request via httplib.HTTPConnection.request
            when the response is a 500
                we raise the original exception
                we mark the span as an error
                we capture the correct span tags
        """
        try:
            conn = self.get_http_connection(SOCKET)
            with contextlib.closing(conn):
                conn.request("GET", "/status/500")
                conn.getresponse()
        except httplib.HTTPException:
            resp = sys.exc_info()[1]
            self.assertEqual(self.to_str(resp.read()), "500 Internal Server Error")
            self.assertEqual(resp.status, 500)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assert_is_not_measured(span)
        self.assertEqual(span.span_type, "http")
        self.assertEqual(span.service, "tests.contrib.httplib")
        self.assertEqual(span.name, self.SPAN_NAME)
        self.assertEqual(span.error, 1)
        self.assertEqual(span.get_tag("http.method"), "GET")
        self.assertEqual(span.get_tag("component"), "httplib")
        self.assertEqual(span.get_tag("span.kind"), "client")
        self.assertEqual(span.get_tag("out.host"), "localhost")
        assert_span_http_status_code(span, 500)
        self.assertEqual(span.get_tag("http.url"), URL_500)

    def test_httplib_request_non_200_request(self):
        """
        When making a GET request via httplib.HTTPConnection.request
            when the response is a non-200
                we raise the original exception
                we mark the span as an error
                we capture the correct span tags
        """
        try:
            conn = self.get_http_connection(SOCKET)
            with contextlib.closing(conn):
                conn.request("GET", "/status/404")
                conn.getresponse()
        except httplib.HTTPException:
            resp = sys.exc_info()[1]
            self.assertEqual(self.to_str(resp.read()), "404 Not Found")
            self.assertEqual(resp.status, 404)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assert_is_not_measured(span)
        self.assertEqual(span.span_type, "http")
        self.assertEqual(span.service, "tests.contrib.httplib")
        self.assertEqual(span.name, self.SPAN_NAME)
        self.assertEqual(span.error, 0)
        self.assertEqual(span.get_tag("http.method"), "GET")
        self.assertEqual(span.get_tag("component"), "httplib")
        self.assertEqual(span.get_tag("span.kind"), "client")
        self.assertEqual(span.get_tag("out.host"), "localhost")
        assert_span_http_status_code(span, 404)
        self.assertEqual(span.get_tag("http.url"), URL_404)

    def test_httplib_request_get_request_disabled(self):
        """
        When making a GET request via httplib.HTTPConnection.request
            when the tracer is disabled
                we do not capture any spans
        """
        self.tracer.enabled = False
        conn = self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            conn.request("GET", "/status/200")
            resp = conn.getresponse()
            self.assertEqual(self.to_str(resp.read()), "")
            self.assertEqual(resp.status, 200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 0)

    def test_httplib_request_get_request_disabled_and_enabled(self):
        """
        When making a GET request via httplib.HTTPConnection.request
            when the tracer is disabled
                we do not capture any spans
        """
        self.tracer.enabled = False
        conn = self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            conn.request("GET", "/status/200")
            self.tracer.enabled = True
            resp = conn.getresponse()
            self.assertEqual(self.to_str(resp.read()), "")
            self.assertEqual(resp.status, 200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 0)

    def test_httplib_request_and_response_headers(self):
        # Disabled when not configured
        conn = self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            conn.request("GET", "/status/200", headers={"my-header": "my_value"})
            conn.getresponse()
            spans = self.pop_spans()
            s = spans[0]
            self.assertEqual(s.get_tag("http.request.headers.my_header"), None)
            self.assertEqual(s.get_tag("http.response.headers.access_control_allow_origin"), None)

        # Enabled when configured
        with self.override_config("httplib", {}):
            from ddtrace.internal.settings.integration import IntegrationConfig

            integration_config: IntegrationConfig = config.httplib
            integration_config.http.trace_headers(["my-header", "access-control-allow-origin"])
            conn = self.get_http_connection(SOCKET)
            with contextlib.closing(conn):
                conn.request("GET", "/status/200", headers={"my-header": "my_value"})
                conn.getresponse()
                spans = self.pop_spans()
        s = spans[0]
        self.assertEqual(s.get_tag("http.request.headers.my-header"), "my_value")
        self.assertEqual(s.get_tag("http.response.headers.access-control-allow-origin"), "*")

    def test_urllib_request(self):
        """
        When making a request via urllib.request.urlopen
           we return the original response
           we capture a span for the request
        """
        with override_global_tracer(self.tracer):
            resp = urlopen(URL_200)

        self.assertEqual(self.to_str(resp.read()), "")
        self.assertEqual(resp.getcode(), 200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assert_is_not_measured(span)
        self.assertEqual(span.span_type, "http")
        self.assertEqual(span.service, "tests.contrib.httplib")
        self.assertEqual(span.name, self.SPAN_NAME)
        self.assertEqual(span.error, 0)
        self.assertEqual(span.get_tag("http.method"), "GET")
        assert_span_http_status_code(span, 200)
        self.assertEqual(span.get_tag("http.url"), URL_200)
        self.assertEqual(span.get_tag("component"), "httplib")
        assert span.get_tag("span.kind") == "client"

    def test_urllib_request_https(self):
        """
        When making a request via urllib.request.urlopen
           when making an HTTPS connection
               we return the original response
               we capture a span for the request
        """
        # TODO: figure out how to use https in our local httpbin container
        url = f"https://{SOCKET}/status/200"
        with override_global_tracer(self.tracer), self.https_over_plain_tcp():
            resp = urlopen(url)
            self.assertEqual(resp.getcode(), 200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assert_is_not_measured(span)
        self.assertEqual(span.span_type, "http")
        self.assertEqual(span.service, "tests.contrib.httplib")
        self.assertEqual(span.name, self.SPAN_NAME)
        self.assertEqual(span.error, 0)
        self.assertEqual(span.get_tag("http.method"), "GET")
        self.assertEqual(span.get_tag("component"), "httplib")
        self.assertEqual(span.get_tag("span.kind"), "client")
        self.assertEqual(span.get_tag("out.host"), "localhost")
        assert_span_http_status_code(span, 200)
        self.assertEqual(span.get_tag("http.url"), url)

    def test_urllib_request_object(self):
        """
        When making a request via urllib.request.urlopen
           with a urllib.request.Request object
               we return the original response
               we capture a span for the request
        """
        req = Request(URL_200)
        with override_global_tracer(self.tracer):
            resp = urlopen(req)

        self.assertEqual(self.to_str(resp.read()), "")
        self.assertEqual(resp.getcode(), 200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assert_is_not_measured(span)
        self.assertEqual(span.span_type, "http")
        self.assertEqual(span.service, "tests.contrib.httplib")
        self.assertEqual(span.name, self.SPAN_NAME)
        self.assertEqual(span.error, 0)
        self.assertEqual(span.get_tag("http.method"), "GET")
        assert_span_http_status_code(span, 200)
        self.assertEqual(span.get_tag("http.url"), URL_200)
        self.assertEqual(span.get_tag("component"), "httplib")
        self.assertEqual(span.get_tag("span.kind"), "client")
        self.assertEqual(span.get_tag("out.host"), "localhost")

    def test_urllib_request_opener(self):
        """
        When making a request via urllib.request.OpenerDirector
           we return the original response
           we capture a span for the request
        """
        opener = build_opener()
        with override_global_tracer(self.tracer):
            resp = opener.open(URL_200)

        self.assertEqual(self.to_str(resp.read()), "")
        self.assertEqual(resp.getcode(), 200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assert_is_not_measured(span)
        self.assertEqual(span.span_type, "http")
        self.assertEqual(span.service, "tests.contrib.httplib")
        self.assertEqual(span.name, self.SPAN_NAME)
        self.assertEqual(span.error, 0)
        self.assertEqual(span.get_tag("http.method"), "GET")
        assert_span_http_status_code(span, 200)
        self.assertEqual(span.get_tag("http.url"), URL_200)
        self.assertEqual(span.get_tag("component"), "httplib")
        self.assertEqual(span.get_tag("span.kind"), "client")
        self.assertEqual(span.get_tag("out.host"), "localhost")

    def test_httplib_bad_url(self):
        conn = self.get_http_connection("DNE", "80")
        with contextlib.closing(conn):
            with pytest.raises(socket.gaierror):
                conn.request("GET", "/status/500")

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assert_is_not_measured(span)
        self.assertEqual(span.span_type, "http")
        self.assertEqual(span.service, "tests.contrib.httplib")
        self.assertEqual(span.name, self.SPAN_NAME)
        self.assertEqual(span.error, 1)
        self.assertEqual(span.get_tag("http.method"), "GET")
        self.assertEqual(span.get_tag("http.url"), "http://DNE:80/status/500")
        self.assertEqual(span.get_tag("component"), "httplib")
        self.assertEqual(span.get_tag("span.kind"), "client")
        self.assertEqual(span.get_tag("out.host"), "DNE")

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc"))
    def test_schematization_httplib_service_name_default(self):
        conn = self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            conn.request("GET", "/status/200")
            conn.getresponse()

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.service, "mysvc", msg=span.service)

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc"))
    def test_schematization_urlib_service_name_default(self):
        with override_global_tracer(self.tracer):
            urlopen(URL_200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.service, "mysvc", msg=span.service)

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematization_httplib_service_name_v0(self):
        conn = self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            conn.request("GET", "/status/200")
            conn.getresponse()

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.service, "mysvc", msg=span.service)

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematization_urllib_service_name_v0(self):
        with override_global_tracer(self.tracer):
            urlopen(URL_200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.service, "mysvc", msg=span.service)

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematization_httplib_service_name_v1(self):
        conn = self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            conn.request("GET", "/status/200")
            conn.getresponse()

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.service, "mysvc", msg=span.service)

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematization_urllib_service_name_v1(self):
        with override_global_tracer(self.tracer):
            urlopen(URL_200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.service, "mysvc", msg=span.service)

    @TracerTestCase.run_in_subprocess()
    def test_schematization_httplib_unspecified_service_name_default(self):
        conn = self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            conn.request("GET", "/status/200")
            conn.getresponse()

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertIsNone(span.service, msg=span.service)

    @TracerTestCase.run_in_subprocess()
    def test_schematization_urllib_unspecified_service_name_default(self):
        with override_global_tracer(self.tracer):
            urlopen(URL_200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertIsNone(span.service, msg=span.service)

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematization_httplib_unspecified_service_name_v0(self):
        conn = self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            conn.request("GET", "/status/200")
            conn.getresponse()

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertIsNone(span.service, msg=span.service)

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematization_urllib_unspecified_service_name_v0(self):
        with override_global_tracer(self.tracer):
            urlopen(URL_200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertIsNone(span.service, msg=span.service)

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematization_httplib_unspecified_service_name_v1(self):
        conn = self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            conn.request("GET", "/status/200")
            conn.getresponse()

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.service, DEFAULT_SPAN_SERVICE_NAME, msg=span.service)

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematization_urllib_unspecified_service_name_v1(self):
        with override_global_tracer(self.tracer):
            urlopen(URL_200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.service, DEFAULT_SPAN_SERVICE_NAME, msg=span.service)

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematization_httplib_unspecified_operation_name_v0(self):
        conn = self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            conn.request("GET", "/status/200")
            conn.getresponse()

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.name, self.SPAN_NAME)

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematization_urllib_unspecified_operation_name_v0(self):
        with override_global_tracer(self.tracer):
            urlopen(URL_200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.name, self.SPAN_NAME)

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematization_httplib_unspecified_operation_name_v1(self):
        conn = self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            conn.request("GET", "/status/200")
            conn.getresponse()

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.name, "http.client.request")

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematization_urllib_unspecified_operation_name_v1(self):
        with override_global_tracer(self.tracer):
            urlopen(URL_200)

        spans = self.pop_spans()
        self.assertEqual(len(spans), 1)
        span = spans[0]
        self.assertEqual(span.name, "http.client.request")

    def test_span_is_finished_when_the_request_raises_a_base_exception(self):
        """AppSec RASP blocks an outgoing request by raising BlockingException.

        It derives from BaseException so no intermediate handler swallows it, which means an
        "except Exception" guard here would leave the span unfinished and active forever.
        """
        from ddtrace.internal._exceptions import BlockingException

        def blocking_send_request(*args, **kwargs):
            raise BlockingException({}, "exploit_prevention", "ssrf", "http://blocked/")

        conn = self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            with mock.patch.object(httplib.HTTPConnection, "_send_request", blocking_send_request):
                with pytest.raises(BlockingException):
                    conn.request("GET", "/status/200")

            assert self.tracer.current_span() is None, "span left current by the block"

        spans = self.pop_spans()
        assert len(spans) == 1
        assert spans[0].duration is not None, "span left unfinished by the block"

    def test_span_is_finished_when_putrequest_raises_a_base_exception(self):
        """Same contract for the putrequest wrapper, which owns the span when used directly."""
        from ddtrace.internal._exceptions import BlockingException

        def blocking_output(*args, **kwargs):
            raise BlockingException({}, "exploit_prevention", "ssrf", "http://blocked/")

        conn = self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            with mock.patch.object(httplib.HTTPConnection, "_output", blocking_output):
                with pytest.raises(BlockingException):
                    conn.putrequest("GET", "/status/200")

            assert self.tracer.current_span() is None, "span left current by the block"

        spans = self.pop_spans()
        assert len(spans) == 1
        assert spans[0].duration is not None, "span left unfinished by the block"

    def test_a_reused_connection_gets_a_fresh_span_after_a_block(self):
        """Connections are reusable, so a finished span must not stay attached to one.

        _wrap_putrequest reuses whatever _datadog_span the connection already carries, so leaving
        a finished one behind means the next request on that connection reports nothing.
        """
        from ddtrace.internal._exceptions import BlockingException

        def blocking_send_request(*args, **kwargs):
            raise BlockingException({}, "exploit_prevention", "ssrf", "http://blocked/")

        conn = self.get_http_connection(SOCKET)
        with contextlib.closing(conn):
            with mock.patch.object(httplib.HTTPConnection, "_send_request", blocking_send_request):
                with pytest.raises(BlockingException):
                    conn.request("GET", "/status/200")

            assert not hasattr(conn, "_datadog_span"), "finished span left attached to the connection"

            conn.request("GET", "/status/200")
            conn.getresponse()

        spans = self.pop_spans()
        assert len(spans) == 2, "the retry on the reused connection reported no span"
        assert all(span.duration is not None for span in spans)

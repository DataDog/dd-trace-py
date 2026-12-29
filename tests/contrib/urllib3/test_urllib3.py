from collections import OrderedDict
from collections.abc import Mapping
import json
from unittest import mock

import pytest
import urllib3
from urllib3._collections import HTTPHeaderDict

from ddtrace import config
from ddtrace._trace.span import _get_64_highest_order_bits_as_hex
from ddtrace.constants import ERROR_MSG
from ddtrace.constants import ERROR_STACK
from ddtrace.constants import ERROR_TYPE
from ddtrace.contrib.internal.urllib3.patch import patch
from ddtrace.contrib.internal.urllib3.patch import unpatch
from ddtrace.ext import http
from ddtrace.internal.schema.default import DEFAULT_SPAN_SERVICE_NAME
from tests.contrib.config import HTTPBIN_CONFIG
from tests.utils import TracerTestCase
from tests.utils import snapshot


# host:port of httpbin container
HOST = HTTPBIN_CONFIG["host"]
PORT = HTTPBIN_CONFIG["port"]
SOCKET = f"{HOST}:{PORT}"
URL_200 = f"http://{SOCKET}/status/200"
URL_500 = f"http://{SOCKET}/status/500"


class BaseUrllib3TestCase(TracerTestCase):
    """Provides the setup and teardown for patching/unpatching the urllib3 integration"""

    def setUp(self):
        super().setUp()

        patch()
        self.http = urllib3.PoolManager()

    def tearDown(self):
        super().tearDown()
        unpatch()


class TestUrllib3(BaseUrllib3TestCase):
    def test_HTTPConnectionPool_traced(self):
        """Tests that requests made from the HTTPConnectionPool are traced"""
        pool = urllib3.connectionpool.HTTPConnectionPool(HOST, PORT)
        # Test a relative URL
        r = pool.request("GET", "/status/200")
        assert r.status == 200
        spans = self.pop_spans()
        assert len(spans) == 1
        s = spans[0]
        assert s.get_tag(http.URL) == URL_200
        assert s.get_tag("component") == "urllib3"
        assert s.get_tag("span.kind") == "client"
        assert s.get_tag("out.host") == HOST

        # Test an absolute URL
        r = pool.request("GET", URL_200)
        assert r.status == 200
        assert len(self.pop_spans()) == 1

    def test_traced_connection_from_url(self):
        """Tests tracing from ``connection_from_url`` is set up"""
        conn = urllib3.connectionpool.connection_from_url(URL_200)
        resp = conn.request("GET", "/")
        assert resp.status == 200
        spans = self.pop_spans()
        assert len(spans) == 1
        s = spans[0]
        assert s.get_tag(http.URL) == "http://" + SOCKET + "/"
        assert s.get_tag("component") == "urllib3"
        assert s.get_tag("span.kind") == "client"
        assert s.get_tag("out.host") == HOST

    def test_resource_path(self):
        """Tests that a successful request tags a single span with the URL"""
        resp = self.http.request("GET", URL_200)
        assert resp.status == 200
        spans = self.pop_spans()
        assert len(spans) == 1
        s = spans[0]
        assert s.get_tag("http.url") == URL_200
        assert s.get_tag("component") == "urllib3"
        assert s.get_tag("span.kind") == "client"
        assert s.get_tag("out.host") == HOST

    def test_resource_with_otel_semantics(self):
        with self.override_global_config(dict(_otel_trace_semantics_enabled=True)):
            resp = self.http.request("GET", URL_200)

        assert resp.status == 200
        spans = self.pop_spans()
        assert len(spans) == 1
        span = spans[0]
        assert span.resource == "GET"
        assert span.get_tag("http.request.method") == "GET"
        assert span.get_tag("url.full") == URL_200
        assert span.get_tag("http.method") is None
        assert span.get_tag("http.url") is None

    def _otel_pool_tags(self, pool):
        with self.override_global_config(dict(_otel_trace_semantics_enabled=True)), pytest.raises(Exception):
            pool.urlopen("GET", "/x", retries=False)
        span = self.pop_spans()[0]
        return {**span.get_tags(), **span.get_metrics()}

    def test_otel_semantics_keeps_non_default_scheme_port(self):
        tags = self._otel_pool_tags(urllib3.HTTPConnectionPool("localhost", port=443, timeout=0.1))
        assert tags["url.full"] == "http://localhost:443/x"
        assert tags["server.port"] == 443

    def test_otel_semantics_ipv6_host(self):
        tags = self._otel_pool_tags(urllib3.HTTPConnectionPool("::1", port=1, timeout=0.1))
        assert tags["url.full"] == "http://[::1]:1/x"
        assert tags["server.address"] == "::1"
        assert tags["server.port"] == 1

    def test_tracer_disabled(self):
        """Tests a disabled tracer produces no spans on request"""
        self.tracer.enabled = False
        out = self.http.request("GET", URL_200)
        assert out.status == 200
        spans = self.pop_spans()
        assert len(spans) == 0

    def test_args_kwargs(self):
        """
        Test that args are kwargs are correctly inferred from the target function's
        signature.

        The args/kwargs used in the integration are:
            - method (idx 0)
            - url (idx 1)
            - headers (idx 3)
        """
        inputs = [
            (("POST", URL_200, b"payload", {"accept": "*"}), {}),
            (("POST", URL_200, b"payload"), {"headers": {"accept": "*"}}),
            (("POST", URL_200), {"headers": {"accept": "*"}}),
            (("POST",), {"url": URL_200, "headers": {"accept": "*"}}),
            ((), {"method": "POST", "url": URL_200, "headers": {"accept": "*"}}),
        ]

        for args, kwargs in inputs:
            with self.override_http_config("urllib3", {"_header_tags": dict()}):
                config.urllib3.http.trace_headers(["accept"])
                pool = urllib3.connectionpool.HTTPConnectionPool(HOST, PORT)
                out = pool.urlopen(*args, **kwargs)
            assert out.status == 200
            spans = self.pop_spans()
            assert len(spans) == 1
            s = spans[0]
            assert s.get_tag(http.METHOD) == "POST"
            assert s.get_tag(http.STATUS_CODE) == "200"
            assert s.get_tag(http.URL) == URL_200
            assert s.get_tag("http.request.headers.accept") == "*"
            assert s.get_tag("component") == "urllib3"
            assert s.get_tag("span.kind") == "client"
            assert s.get_tag("out.host") == HOST

    def test_untraced_request(self):
        """Disabling tracing with unpatch should submit no spans"""
        # Assumes patching is done in the setUp of the test
        unpatch()

        out = self.http.request("GET", URL_200)
        assert out.status == 200
        spans = self.pop_spans()
        assert len(spans) == 0

    def test_double_patch(self):
        """Ensure that double patch doesn't duplicate instrumentation"""
        patch()
        connpool = urllib3.connectionpool.HTTPConnectionPool(HOST, PORT)

        out = connpool.urlopen("GET", URL_200)
        assert out.status == 200
        spans = self.pop_spans()
        assert len(spans) == 1

    def test_200(self):
        """Test 200 span tags"""
        out = self.http.request("GET", URL_200)
        assert out.status == 200
        spans = self.pop_spans()
        assert len(spans) == 1
        s = spans[0]
        assert s.get_tag(http.METHOD) == "GET"
        assert s.get_tag(http.URL) == URL_200
        assert s.get_tag(http.STATUS_CODE) == "200"
        assert s.get_tag("component") == "urllib3"
        assert s.get_tag("span.kind") == "client"
        assert s.get_tag("out.host") == HOST
        assert s.error == 0
        assert s.span_type == "http"
        assert http.QUERY_STRING not in s.get_tags()

    def test_200_query_string(self):
        """Tests query string tag is added when trace_query_string config is set"""
        query_string = "key=value&key2=value2"
        URL_200_QS = URL_200 + "?" + query_string
        with self.override_http_config("urllib3", dict(trace_query_string=True)):
            out = self.http.request("GET", URL_200_QS)
            assert out.status == 200

        spans = self.pop_spans()
        assert len(spans) == 1
        s = spans[0]
        assert s.get_tag(http.METHOD) == "GET"
        assert s.get_tag(http.STATUS_CODE) == "200"
        assert s.get_tag(http.URL) == URL_200_QS
        assert s.get_tag("component") == "urllib3"
        assert s.get_tag("span.kind") == "client"
        assert s.get_tag("out.host") == HOST
        assert s.error == 0
        assert s.span_type == "http"
        assert s.get_tag(http.QUERY_STRING) == query_string

    def test_post_500(self):
        """Test a request with method POST and expected status 500"""
        out = self.http.request("POST", URL_500)
        assert out.status == 500
        spans = self.pop_spans()
        assert len(spans) == 1
        s = spans[0]
        assert s.get_tag(http.METHOD) == "POST"
        assert s.get_tag(http.STATUS_CODE) == "500"
        assert s.get_tag(http.URL) == URL_500
        assert s.get_tag("component") == "urllib3"
        assert s.get_tag("span.kind") == "client"
        assert s.get_tag("out.host") == HOST
        assert s.error == 1

    def test_connection_retries(self):
        """Tests a connection error results in error spans with proper exc info"""
        retries = 3
        try:
            self.http.request("GET", f"http://{HOST}:9999", retries=retries)
        except Exception:
            pass
        else:
            assert 0, "expected error"

        spans = self.pop_spans()
        assert len(spans) == 4  # Default retry behavior is 3 retries + original request
        for i, s in enumerate(spans):
            assert s.get_tag(http.METHOD) == "GET"
            if i > 0:
                assert s.get_tag(http.RETRIES_REMAIN) == str(retries - i)
            assert s.error == 1
            assert "Failed to establish a new connection" in s.get_tag(ERROR_MSG)
            assert "Failed to establish a new connection" in s.get_tag(ERROR_STACK)
            assert "Traceback (most recent call last)" in s.get_tag(ERROR_STACK)
            assert "urllib3.exceptions.MaxRetryError" in s.get_tag(ERROR_TYPE)

    def test_default_service_name(self):
        """Test the default service name is set"""
        out = self.http.request("GET", URL_200)
        assert out.status == 200
        spans = self.pop_spans()
        assert len(spans) == 1
        s = spans[0]
        assert s.service == "urllib3"

    def test_user_set_service_name(self):
        """Test the user-set service name is set on the span"""
        with self.override_config("urllib3", dict(split_by_domain=False, service_name="clients")):
            out = self.http.request("GET", URL_200)
        assert out.status == 200
        spans = self.pop_spans()
        assert len(spans) == 1
        s = spans[0]

        assert s.service == "clients"

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc"))
    def test_schematized_service_name_default(self):
        """Test the user-set service name is set on the span"""
        with self.override_config("urllib3", dict(split_by_domain=False)):
            out = self.http.request("GET", URL_200)
        assert out.status == 200
        spans = self.pop_spans()
        assert len(spans) == 1
        s = spans[0]

        assert s.service == "urllib3"

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematized_service_name_v0(self):
        """Test the user-set service name is set on the span"""
        with self.override_config("urllib3", dict(split_by_domain=False)):
            out = self.http.request("GET", URL_200)
        assert out.status == 200
        spans = self.pop_spans()
        assert len(spans) == 1
        s = spans[0]

        assert s.service == "urllib3"

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_SERVICE="mysvc", DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_service_name_v1(self):
        """Test the user-set service name is set on the span"""
        with self.override_config("urllib3", dict(split_by_domain=False)):
            out = self.http.request("GET", URL_200)
        assert out.status == 200
        spans = self.pop_spans()
        assert len(spans) == 1
        s = spans[0]

        assert s.service == "mysvc"

    @TracerTestCase.run_in_subprocess()
    def test_schematized_unspecified_service_name_default(self):
        """Test the user-set service name is set on the span"""
        with self.override_config("urllib3", dict(split_by_domain=False)):
            out = self.http.request("GET", URL_200)
        assert out.status == 200
        spans = self.pop_spans()
        assert len(spans) == 1
        s = spans[0]

        assert s.service == "urllib3"

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematized_unspecified_service_name_v0(self):
        """Test the user-set service name is set on the span"""
        with self.override_config("urllib3", dict(split_by_domain=False)):
            out = self.http.request("GET", URL_200)
        assert out.status == 200
        spans = self.pop_spans()
        assert len(spans) == 1
        s = spans[0]

        assert s.service == "urllib3"

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_unspecified_service_name_v1(self):
        """Test the user-set service name is set on the span"""
        with self.override_config("urllib3", dict(split_by_domain=False)):
            out = self.http.request("GET", URL_200)
        assert out.status == 200
        spans = self.pop_spans()
        assert len(spans) == 1
        s = spans[0]

        assert s.service == DEFAULT_SPAN_SERVICE_NAME

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v0"))
    def test_schematized_operation_name_v0(self):
        """Test the user-set service name is set on the span"""
        with self.override_config("urllib3", dict(split_by_domain=False)):
            out = self.http.request("GET", URL_200)
        assert out.status == 200
        spans = self.pop_spans()
        assert len(spans) == 1
        s = spans[0]

        assert s.name == "urllib3.request"

    @TracerTestCase.run_in_subprocess(env_overrides=dict(DD_TRACE_SPAN_ATTRIBUTE_SCHEMA="v1"))
    def test_schematized_operation_name_v1(self):
        """Test the user-set service name is set on the span"""
        with self.override_config("urllib3", dict(split_by_domain=False)):
            out = self.http.request("GET", URL_200)
        assert out.status == 200
        spans = self.pop_spans()
        assert len(spans) == 1
        s = spans[0]

        assert s.name == "http.client.request"

    def test_parent_service_name_split_by_domain(self):
        """
        Tests the request span does not inherit the service name when
        split_by_domain is set to True
        """
        with self.override_config("urllib3", dict(split_by_domain=True)):
            with self.tracer.trace("parent.span", service="web"):
                out = self.http.request("GET", URL_200)
                assert out.status == 200

        spans = self.pop_spans()
        assert len(spans) == 2
        s = spans[1]

        assert s.name == "urllib3.request"
        assert s.service == SOCKET

    def test_parent_without_service_name(self):
        """Test that span with a parent with no service defaults to the hostname"""
        with self.override_config("urllib3", dict(split_by_domain=True)):
            with self.tracer.trace("parent.span"):
                out = self.http.request("GET", URL_200)
                assert out.status == 200

            spans = self.pop_spans()
            assert len(spans) == 2
            s = spans[1]

            assert s.name == "urllib3.request"
            assert s.service == SOCKET

    def test_split_by_domain_remove_auth_in_url(self):
        """Tests that only the hostname is used as the default service name"""
        with self.override_config("urllib3", dict(split_by_domain=True)):
            out = self.http.request("GET", f"http://user:pass@{SOCKET}")
            assert out.status == 200

            spans = self.pop_spans()
            assert len(spans) == 1
            s = spans[0]

            assert s.service == SOCKET

    def test_split_by_domain_includes_port(self):
        """Test the port is included if not 80 or 443"""
        with self.override_config("urllib3", dict(split_by_domain=True)):
            with pytest.raises(urllib3.exceptions.MaxRetryError):
                # Using a port the service is not listening on will throw an error, which is fine
                self.http.request("GET", "http://httpbin.org:8000/hello", timeout=0.0001, retries=0)

            spans = self.pop_spans()
            assert len(spans) == 1
            s = spans[0]

            assert s.error == 1
            assert s.service == "httpbin.org:8000"

    def test_request_and_response_headers(self):
        """Tests the headers are added as tag when the headers are whitelisted"""
        self.http.request("GET", URL_200, headers={"my-header": "my_value"})
        spans = self.pop_spans()
        assert len(spans) == 1
        s = spans[0]
        assert s.get_tag("http.request.headers.my-header") is None
        assert s.get_tag("http.response.headers.access-control-allow-origin") is None

        # Enabled when explicitly configured
        with self.override_http_config("urllib3", {"_header_tags": dict()}):
            config.urllib3.http.trace_headers(["my-header", "access-control-allow-origin"])
            self.http.request("GET", URL_200, headers={"my-header": "my_value"})
            spans = self.pop_spans()
        assert len(spans) == 1
        s = spans[0]
        assert s.get_tag("http.request.headers.my-header") == "my_value"
        assert s.get_tag("http.response.headers.access-control-allow-origin") == "*"

    def test_distributed_tracing_enabled(self):
        """Tests distributed tracing headers are passed by default"""
        # Check that distributed tracing headers are passed down; raise an error rather than make the
        # request since we don't care about the response at all
        config.urllib3["distributed_tracing"] = True
        with mock.patch(
            "urllib3.connectionpool.HTTPConnectionPool._make_request", side_effect=ValueError
        ) as m_make_request:
            with pytest.raises(ValueError):
                self.http.request("GET", URL_200)

            spans = self.pop_spans()
            s = spans[0]
            expected_headers = {
                "x-datadog-trace-id": str(s._trace_id_64bits),
                "x-datadog-parent-id": str(s.span_id),
                "x-datadog-sampling-priority": "1",
                "x-datadog-tags": f"_dd.p.dm=-0,_dd.p.tid={_get_64_highest_order_bits_as_hex(s.trace_id)}",
                "traceparent": s.context._traceparent,
                # outgoing headers must contain last parent span id in tracestate
                "tracestate": s.context._tracestate.replace("dd=", f"dd=p:{s.span_id:016x};"),
            }

            if int(urllib3.__version__.split(".")[0]) >= 2:
                m_make_request.assert_called_with(
                    mock.ANY,
                    "GET",
                    "/status/200",
                    body=None,
                    chunked=mock.ANY,
                    headers=expected_headers,
                    timeout=mock.ANY,
                    retries=mock.ANY,
                    response_conn=mock.ANY,
                    preload_content=mock.ANY,
                    decode_content=mock.ANY,
                )
            else:
                m_make_request.assert_called_with(
                    mock.ANY,
                    "GET",
                    "/status/200",
                    body=None,
                    chunked=mock.ANY,
                    headers=expected_headers,
                    timeout=mock.ANY,
                )

    def test_injection_leaves_shared_headers_unchanged(self):
        config.urllib3["distributed_tracing"] = True
        multi_value = HTTPHeaderDict({"x-app": "1"})
        multi_value.add("x-multi", "a")
        multi_value.add("x-multi", "b")
        for shared in ({"x-app": "1"}, multi_value):
            before = list(shared.items())
            pool = urllib3.PoolManager(headers=shared)
            connection_pool = urllib3.connectionpool.HTTPConnectionPool(HOST, PORT)
            for send in (
                lambda: pool.request("GET", URL_200),
                lambda: connection_pool.urlopen("GET", "/status/200", None, shared),
                lambda: connection_pool.urlopen("GET", "/status/200", headers=shared),
            ):
                sent = []

                def make_request(*args, **kwargs):
                    sent.append(kwargs["headers"])
                    raise ValueError

                with mock.patch("urllib3.connectionpool.HTTPConnectionPool._make_request", side_effect=make_request):
                    for _ in range(2):
                        with pytest.raises(ValueError):
                            send()

                spans = self.pop_spans()
                assert [h["x-datadog-parent-id"] for h in sent] == [str(s.span_id) for s in spans]
                assert all(type(h) is type(shared) for h in sent)
                assert [[item for item in h.items() if item[0] in shared] for h in sent] == [before] * 2
                assert list(shared.items()) == before

    def test_headers_of_any_mapping_are_all_sent(self):
        class ReadOnly(Mapping):
            def __getitem__(self, name):
                return dict(self.items())[name]

            def __iter__(self):
                return (k for k, _ in self.items())

            def __len__(self):
                return 2

            def items(self):
                return [("x-multi", "a"), ("x-multi", "b")]

        class Tenant(HTTPHeaderDict):
            def __init__(self, tenant, *args):
                super().__init__(*args)

        config.urllib3["distributed_tracing"] = True
        tenant = Tenant("t")
        tenant.add("x-multi", "a")
        tenant.add("x-multi", "b")
        for headers in (ReadOnly(), tenant):
            with mock.patch(
                "urllib3.connectionpool.HTTPConnectionPool._make_request", side_effect=ValueError
            ) as make_request:
                with pytest.raises(ValueError):
                    urllib3.PoolManager().request("GET", URL_200, headers=headers)
            (span,) = self.pop_spans()
            sent = make_request.call_args.kwargs["headers"]
            assert [v for k, v in sent.items() if k == "x-multi"] == ["a", "b"]
            assert sent["x-datadog-parent-id"] == str(span.span_id)

    def test_header_values_that_are_not_text(self):
        config.urllib3["distributed_tracing"] = True
        headers = OrderedDict([("authorization", b"secret"), ("x-app", b"1"), ("x-count", 5), ("x-text", "a")])
        with self.override_http_config("urllib3", {"_header_tags": dict()}):
            config.urllib3.http.trace_headers(["x-app", "x-count", "x-text"])
            pool = urllib3.connectionpool.HTTPConnectionPool(HOST, PORT)
            response = pool.urlopen(
                "GET", f"/redirect-to?url=http://other.test:{PORT}/headers", headers=headers, assert_same_host=False
            )
        sent = {k.lower(): "".join(v) for k, v in json.loads(response.data)["headers"].items()}
        assert (sent["x-app"], sent["x-count"], sent["x-text"]) == ("1", "5", "a")
        for span in self.pop_spans():
            assert [span.get_tag(f"http.request.headers.{name}") for name in ("x-app", "x-count", "x-text")] == [
                "1",
                "5",
                "a",
            ]

    def test_distributed_tracing_disabled(self):
        """Test with distributed tracing disabled does not propagate the headers"""
        config.urllib3["distributed_tracing"] = False
        with mock.patch(
            "urllib3.connectionpool.HTTPConnectionPool._make_request", side_effect=ValueError
        ) as m_make_request:
            with pytest.raises(ValueError):
                self.http.request("GET", URL_200)

            if int(urllib3.__version__.split(".")[0]) >= 2:
                m_make_request.assert_called_with(
                    mock.ANY,
                    "GET",
                    "/status/200",
                    body=None,
                    chunked=mock.ANY,
                    headers={},
                    timeout=mock.ANY,
                    retries=mock.ANY,
                    response_conn=mock.ANY,
                    preload_content=mock.ANY,
                    decode_content=mock.ANY,
                )
            else:
                m_make_request.assert_called_with(
                    mock.ANY,
                    "GET",
                    "/status/200",
                    body=None,
                    chunked=mock.ANY,
                    headers={},
                    timeout=mock.ANY,
                )


@pytest.fixture()
def patch_urllib3():
    patch()
    try:
        yield
    finally:
        unpatch()


@snapshot(ignores=["meta.out.host", "meta.http.url", "meta.server.address"])
def test_urllib3_poolmanager_snapshot(patch_urllib3):
    pool = urllib3.PoolManager()
    pool.request("GET", URL_200)


@snapshot(ignores=["meta.out.host", "meta.http.url", "meta.server.address"])
def test_urllib3_connectionpool_snapshot(patch_urllib3):
    pool = urllib3.connectionpool.HTTPConnectionPool(HOST, PORT)
    pool.request("GET", "/status/200")

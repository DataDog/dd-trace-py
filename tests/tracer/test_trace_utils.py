import asyncio
from ipaddress import ip_network
from types import SimpleNamespace
from unittest import mock
import wsgiref.headers

from hypothesis import given
from hypothesis.strategies import booleans
from hypothesis.strategies import dictionaries
from hypothesis.strategies import floats
from hypothesis.strategies import lists
from hypothesis.strategies import none
from hypothesis.strategies import recursive
from hypothesis.strategies import text
from hypothesis.strategies import tuples
import pytest

from ddtrace import config
from ddtrace.contrib import trace_utils as public_trace_utils
from ddtrace.contrib.internal import trace_utils
from ddtrace.contrib.internal import trace_utils_async
from ddtrace.contrib.internal.trace_utils import _get_request_header_client_ip
from ddtrace.ext import http
from ddtrace.internal import core
from ddtrace.internal.compat import ensure_text
from ddtrace.internal.constants import W3C_TRACESTATE_KEY
from ddtrace.internal.settings._config import DD_TRACE_OBFUSCATION_QUERY_STRING_REGEXP_DEFAULT
from ddtrace.internal.settings._config import Config
from ddtrace.internal.settings.integration import IntegrationConfig
from ddtrace.propagation.http import HTTP_HEADER_PARENT_ID
from ddtrace.propagation.http import HTTP_HEADER_TRACE_ID
from ddtrace.propagation.http import HTTPPropagator
from ddtrace.trace import Context
from ddtrace.trace import Span
from tests.utils import override_global_config


@pytest.fixture
def int_config():
    c = Config()
    c.myint = IntegrationConfig(c, "myint")
    return c


@pytest.fixture
def span(tracer):
    with tracer.trace(name="myint") as span:
        yield span


def test_copy_trace_level_tags_copies_independent_otel_tracestate():
    parent = Span("parent", trace_id=1, span_id=1)
    target = Span("target", trace_id=2, span_id=2)
    parent.context.sampling_priority = 1
    parent.context._publish_sampling_decision(1, 0.1, True)

    trace_utils._copy_trace_level_tags(target, parent)

    assert target.context.sampling_priority == parent.context.sampling_priority
    assert target.context._meta[W3C_TRACESTATE_KEY] == parent.context._meta[W3C_TRACESTATE_KEY]
    assert target.context._meta is not parent.context._meta

    target.context._publish_sampling_decision(1, 0.0, False)

    _ = target.context._tracestate
    assert ";th:" not in target.context._meta[W3C_TRACESTATE_KEY]
    assert ";th:" in parent.context._meta[W3C_TRACESTATE_KEY]


def test_copy_trace_level_tags_preserves_inherited_otel_fields():
    parent = Span("parent", trace_id=1, span_id=1)
    target = Span("target", trace_id=2, span_id=2)
    parent.context.sampling_priority = 1
    parent.context._meta[W3C_TRACESTATE_KEY] = "congo=value,ot=rv:1234567890abcd;th:e6666666666668;future:value"

    trace_utils._copy_trace_level_tags(target, parent)

    assert target.context._meta[W3C_TRACESTATE_KEY] == "ot=rv:1234567890abcd;th:e6666666666668;future:value"
    assert target.context._tracestate == "dd=s:1,ot=rv:1234567890abcd;th:e6666666666668;future:value"


class TestHeaders:
    @pytest.fixture()
    def span(self):
        yield Span("some_span")

    @pytest.fixture()
    def config(self):
        yield Config()

    @pytest.fixture()
    def integration_config(self, config):
        yield IntegrationConfig(config, "test")

    def test_it_does_not_break_if_no_headers(self, span, integration_config):
        trace_utils._store_request_headers(None, span, integration_config)
        trace_utils._store_response_headers(None, span, integration_config)

    def test_it_does_not_break_if_headers_are_not_a_dict(self, span, integration_config):
        trace_utils._store_request_headers(list(), span, integration_config)
        trace_utils._store_response_headers(list(), span, integration_config)

    def test_it_accept_headers_as_list_of_tuples(self, span, integration_config):
        """
        :type span: Span
        :type integration_config: IntegrationConfig
        """
        integration_config.http.trace_headers(["Content-Type", "Max-Age"])
        trace_utils._store_request_headers([("Content-Type", "some;value;content-type")], span, integration_config)
        assert span.get_tag("http.request.headers.content-type") == "some;value;content-type"
        assert None is span.get_tag("http.request.headers.other")

    def test_store_multiple_request_headers_as_dict(self, span, integration_config):
        """
        :type span: Span
        :type integration_config: IntegrationConfig
        """
        integration_config.http.trace_headers(["Content-Type", "Max-Age"])
        trace_utils._store_request_headers(
            {
                "Content-Type": "some;value;content-type",
                "Max-Age": "some;value;max_age",
                "Other": "some;value;other",
            },
            span,
            integration_config,
        )
        assert span.get_tag("http.request.headers.content-type") == "some;value;content-type"
        assert span.get_tag("http.request.headers.max-age") == "some;value;max_age"
        assert None is span.get_tag("http.request.headers.other")

    def test_store_multiple_response_headers_as_dict(self, span, integration_config):
        """
        :type span: Span
        :type integration_config: IntegrationConfig
        """
        integration_config.http.trace_headers(["Content-Type", "Max-Age"])
        trace_utils._store_response_headers(
            {
                "Content-Type": "some;value;content-type",
                "Max-Age": "some;value;max_age",
                "Other": "some;value;other",
            },
            span,
            integration_config,
        )
        assert span.get_tag("http.response.headers.content-type") == "some;value;content-type"
        assert span.get_tag("http.response.headers.max-age") == "some;value;max_age"
        assert None is span.get_tag("http.response.headers.other")

    def test_numbers_in_headers_names_are_allowed(self, span, integration_config):
        """
        :type span: Span
        :type integration_config: IntegrationConfig
        """
        integration_config.http.trace_headers("Content-Type123")
        trace_utils._store_response_headers(
            {
                "Content-Type123": "some;value",
            },
            span,
            integration_config,
        )
        assert span.get_tag("http.response.headers.content-type123") == "some;value"

    def test_allowed_chars_not_replaced_in_tag_name(self, span, integration_config):
        """
        :type span: Span
        :type integration_config: IntegrationConfig
        """
        # See: https://docs.datadoghq.com/tagging/#defining-tags
        integration_config.http.trace_headers("C0n_t:e/nt-Type")
        trace_utils._store_response_headers(
            {
                "C0n_t:e/nt-Type": "some;value",
            },
            span,
            integration_config,
        )
        assert span.get_tag("http.response.headers.c0n_t:e/nt-type") == "some;value"

    def test_period_is_replaced_by_underscore(self, span, integration_config):
        """
        :type span: Span
        :type integration_config: IntegrationConfig
        """
        # Deviation from https://docs.datadoghq.com/tagging/#defining-tags in order to allow
        # consistent representation of headers having the period in the name.
        integration_config.http.trace_headers("api.token")
        trace_utils._store_response_headers(
            {
                "api.token": "some;value",
            },
            span,
            integration_config,
        )
        assert span.get_tag("http.response.headers.api_token") == "some;value"

    def test_non_allowed_chars_replaced(self, span, integration_config):
        """
        :type span: Span
        :type integration_config: IntegrationConfig
        """
        # See: https://docs.datadoghq.com/tagging/#defining-tags
        integration_config.http.trace_headers("C!#ontent-Type")
        trace_utils._store_response_headers(
            {
                "C!#ontent-Type": "some;value",
            },
            span,
            integration_config,
        )
        assert span.get_tag("http.response.headers.c__ontent-type") == "some;value"

    def test_key_trim_leading_trailing_spaced(self, span, integration_config):
        """
        :type span: Span
        :type integration_config: IntegrationConfig
        """
        integration_config.http.trace_headers("Content-Type")
        trace_utils._store_response_headers(
            {
                "   Content-Type   ": "some;value",
            },
            span,
            integration_config,
        )
        assert span.get_tag("http.response.headers.content-type") == "some;value"

    def test_value_not_trim_leading_trailing_spaced(self, span, integration_config):
        """
        :type span: Span
        :type integration_config: IntegrationConfig
        """
        integration_config.http.trace_headers("Content-Type")
        trace_utils._store_response_headers(
            {
                "Content-Type": "   some;value   ",
            },
            span,
            integration_config,
        )
        assert span.get_tag("http.response.headers.content-type") == "   some;value   "

    def test_no_whitelist(self, span, integration_config):
        """
        :type span: Span
        :type integration_config: IntegrationConfig
        """
        trace_utils._store_response_headers(
            {
                "Content-Type": "some;value",
            },
            span,
            integration_config,
        )
        assert span.get_tag("http.response.headers.content-type") is None

    def test_whitelist_exact(self, span, integration_config):
        """
        :type span: Span
        :type integration_config: IntegrationConfig
        """
        integration_config.http.trace_headers("content-type")
        trace_utils._store_response_headers(
            {
                "Content-Type": "some;value",
            },
            span,
            integration_config,
        )
        assert span.get_tag("http.response.headers.content-type") == "some;value"

    def test_whitelist_case_insensitive(self, span, integration_config):
        """
        :type span: Span
        :type integration_config: IntegrationConfig
        """
        integration_config.http.trace_headers("CoNtEnT-tYpE")
        trace_utils._store_response_headers(
            {
                "cOnTeNt-TyPe": "some;value",
            },
            span,
            integration_config,
        )
        assert span.get_tag("http.response.headers.content-type") == "some;value"

    @pytest.mark.parametrize(
        "headers,expected_hostname,case_sensitive",
        [
            (
                {"referer": "https://example.com/path?query=1"},
                "example.com",
                False,
            ),
            (
                {"referer": "https://example.com:8080/path?query=1"},
                "example.com",
                False,
            ),
            (
                {"Referer": "https://example.com/path?query=1"},
                "example.com",
                True,
            ),
            (
                {"other-header": "value"},
                None,
                False,
            ),
            (
                {"referer": "not-a-valid-url"},
                None,
                False,
            ),
        ],
    )
    def test_referrer_hostname_extraction(self, span, integration_config, headers, expected_hostname, case_sensitive):
        """Test that referrer hostname is correctly extracted from referer header"""
        trace_utils.set_http_meta(
            span, integration_config, request_headers=headers, headers_are_case_sensitive=case_sensitive
        )
        assert span.get_tag("http.referrer_hostname") == expected_hostname

    def test_security_testing_headers_collected_unconditionally(self, span, integration_config):
        assert not integration_config.is_header_tracing_configured
        trace_utils.set_http_meta(
            span,
            integration_config,
            request_headers={
                "x-datadog-endpoint-scan": "scan-uuid-1",
                "x-datadog-security-test": "test-uuid-2",
                "x-other-header": "ignored",
            },
        )
        assert span.get_tag("http.request.headers.x-datadog-endpoint-scan") == "scan-uuid-1"
        assert span.get_tag("http.request.headers.x-datadog-security-test") == "test-uuid-2"
        assert span.get_tag("http.request.headers.x-other-header") is None

    def test_security_testing_headers_absent_when_not_in_request(self, span, integration_config):
        trace_utils.set_http_meta(
            span,
            integration_config,
            request_headers={"content-type": "application/json"},
        )
        assert span.get_tag("http.request.headers.x-datadog-endpoint-scan") is None
        assert span.get_tag("http.request.headers.x-datadog-security-test") is None

    def test_security_testing_headers_case_sensitive_lookup(self, span, integration_config):
        trace_utils.set_http_meta(
            span,
            integration_config,
            request_headers={
                "X-Datadog-Endpoint-Scan": "scan-uuid-3",
                "X-Datadog-Security-Test": "test-uuid-4",
            },
            headers_are_case_sensitive=True,
        )
        assert span.get_tag("http.request.headers.x-datadog-endpoint-scan") == "scan-uuid-3"
        assert span.get_tag("http.request.headers.x-datadog-security-test") == "test-uuid-4"

    def test_security_testing_headers_empty_value_still_tagged(self, span, integration_config):
        # RFC: collect unconditionally — presence of the header with an empty
        # value is still a valid signal.
        trace_utils.set_http_meta(
            span,
            integration_config,
            request_headers={
                "x-datadog-endpoint-scan": "",
                "x-datadog-security-test": "ok",
            },
        )
        assert span.get_tag("http.request.headers.x-datadog-endpoint-scan") == ""
        assert span.get_tag("http.request.headers.x-datadog-security-test") == "ok"

    def test_security_testing_headers_not_propagated_downstream(self, span, integration_config):
        trace_utils.set_http_meta(
            span,
            integration_config,
            request_headers={
                "x-datadog-endpoint-scan": "scan-uuid",
                "x-datadog-security-test": "test-uuid",
            },
        )
        out_headers: dict = {}
        HTTPPropagator.inject(span.context, out_headers)
        assert "x-datadog-endpoint-scan" not in out_headers
        assert "x-datadog-security-test" not in out_headers


@pytest.mark.parametrize(
    "config_val,default,global_service,expected",
    [
        (None, None, None, "tests.tracer"),
        (None, None, "global-svc", "global-svc"),
        (None, "default-svc", None, "default-svc"),
        # Global service should have higher priority than the integration default.
        (None, "default-svc", "global-svc", "global-svc"),
        ("config-svc", "default-svc", None, "config-svc"),
    ],
)
def test_int_service(int_config, config_val, default, global_service, expected):
    if config_val:
        int_config.myint.service = config_val

    if global_service:
        int_config.service = global_service

    assert trace_utils.int_service(None, int_config.myint, default) in [expected, "pytest"]


def test_int_service_integration(int_config, tracer):
    assert trace_utils.int_service(None, int_config.myint) in ["tests.tracer", "pytest"]

    with override_global_config(dict(service="global-svc")):
        # ensure int config picks up overridden changes
        config.myint = int_config.myint
        config.myint.global_config = config

        assert trace_utils.int_service(None, config.myint) == "global-svc"

        with tracer.trace("something", service=trace_utils.int_service(None, config.myint)) as s:
            assert s.service == "global-svc"


@pytest.mark.parametrize(
    "is_user_provided_service,expected",
    [
        # DD_SERVICE was set and happens to equal the inferred base service: it must win.
        (True, "app"),
        # The service was only inferred: keep the integration default.
        (False, "myint-default"),
    ],
)
def test_int_service_global_service_equal_to_inferred_base_service(int_config, is_user_provided_service, expected):
    int_config.service = "app"
    int_config._inferred_base_service = "app"
    int_config._is_user_provided_service = is_user_provided_service
    int_config.myint._default_service = "myint-default"

    assert trace_utils.int_service(None, int_config.myint) == expected


@pytest.mark.parametrize(
    "config_val,default,expected",
    [
        (None, "default-svc", "default-svc"),
        ("config-svc", "default-svc", "config-svc"),
    ],
)
def test_ext_service(int_config, config_val, default, expected):
    if config_val:
        int_config.myint.service = config_val

    assert trace_utils.ext_service(None, int_config.myint, default) == expected


@pytest.mark.subprocess(
    parametrize={
        "DD_TRACE_HEADER_TAGS": [
            "header1 header2 header3:third-header",
            "header1,header2,header3:third-header",
            "header1, header2, header3:third-header",
        ]
    }
)
def test_set_http_meta_with_http_header_tags_config():
    from ddtrace import config
    from ddtrace.contrib.internal.trace_utils import set_http_meta
    from ddtrace.trace import Span

    assert config._trace_http_header_tags == {
        "header1": "",
        "header2": "",
        "header3": "third-header",
    }, config._trace_http_header_tags
    integration_config = config.requests
    assert integration_config.is_header_tracing_configured

    # test request headers
    request_span = Span(name="new_integration.request")
    set_http_meta(
        request_span,
        integration_config,
        request_headers={"header1": "value1", "header2": "value2", "header3": "value3"},
    )
    assert request_span.get_tag("http.request.headers.header1") == "value1"
    assert request_span.get_tag("http.request.headers.header2") == "value2"
    assert request_span.get_tag("third-header") == "value3"

    # test response headers
    response_span = Span(name="new_integration.response")
    set_http_meta(
        response_span,
        integration_config,
        response_headers={"header1": "value1", "header2": "value2", "header3": "value3"},
    )
    assert response_span.get_tag("http.response.headers.header1") == "value1"
    assert response_span.get_tag("http.response.headers.header2") == "value2"
    assert response_span.get_tag("third-header") == "value3"


@mock.patch("ddtrace.internal.settings._config.log")
@pytest.mark.parametrize(
    "error_codes,status_code,error,log_call",
    [
        ("404-400", 400, 1, None),
        ("400-404", 400, 1, None),
        ("400-404", 500, 0, None),
        ("500-520", 530, 0, None),
        ("500-550         ", 530, 1, None),
        ("400-404,419", 419, 1, None),
        ("400,401,403", 401, 1, None),
        ("400-404,X", 0, 0, ("Error status codes was not a number %s", ["X"])),
        ("500-599", 200, 0, None),
    ],
)
def test_set_http_meta_custom_errors(mock_log, span, int_config, error_codes, status_code, error, log_call):
    config._http_server.error_statuses = error_codes
    trace_utils.set_http_meta(span, int_config, status_code=status_code)
    assert span.error == error
    if log_call:
        mock_log.exception.assert_called_once_with(*log_call)
    else:
        mock_log.exception.assert_not_called()


@pytest.mark.subprocess(env={"DD_TRACE_HTTP_SERVER_ERROR_STATUSES": "404-412"})
def test_set_http_meta_custom_errors_via_env():
    from ddtrace import config
    from ddtrace.contrib.internal.trace_utils import set_http_meta
    from ddtrace.internal.settings.integration import IntegrationConfig
    from ddtrace.trace import tracer

    config.myint = IntegrationConfig(config, "myint")
    with tracer.trace("error") as span1:
        set_http_meta(span1, config.myint, status_code=405)
        assert span1.error == 1

    with tracer.trace("noterror") as span2:
        set_http_meta(span2, config.myint, status_code=403)
        assert span2.error == 0

    with tracer.trace("noterror2") as span3:
        set_http_meta(span3, config.myint, status_code=413)
        assert span3.error == 0


@mock.patch("ddtrace._trace.http_meta._store_headers")
def test_set_http_meta_no_headers(mock_store_headers, span, int_config):
    assert int_config.myint.is_header_tracing_configured is False
    trace_utils.set_http_meta(
        span,
        int_config.myint,
        request_headers={"HTTP_REQUEST_HEADER": "value", "user-agent": "dd-agent/1.0.0"},
        response_headers={"HTTP_RESPONSE_HEADER": "value"},
    )
    result_keys = list(span.get_tags().keys())
    result_keys.sort(reverse=True)
    assert result_keys == ["runtime-id", http.USER_AGENT]
    mock_store_headers.assert_not_called()


@mock.patch("ddtrace._trace.http_meta._store_headers")
@pytest.mark.parametrize(
    "user_agent_key,user_agent_value,expected_keys,expected",
    [
        ("http-user-agent", "dd-agent/1.0.0", ["runtime-id", http.USER_AGENT], "dd-agent/1.0.0"),
        ("http-user-agent", None, ["runtime-id"], None),
        ("useragent", True, ["runtime-id"], None),
        ("http-user-agent", False, ["runtime-id"], None),
        ("http-user-agent", [], ["runtime-id"], None),
        ("http-user-agent", {}, ["runtime-id"], None),
    ],
)
def test_set_http_meta_headers_useragent_tracing_enabled(
    mock_store_headers, user_agent_key, user_agent_value, expected_keys, expected, span, int_config
):
    int_config.myint.http._header_tags = {"enabled": True}
    assert int_config.myint.is_header_tracing_configured is True
    trace_utils.set_http_meta(
        span,
        int_config.myint,
        request_headers={user_agent_key: user_agent_value},
    )
    result_keys = list(span.get_tags().keys())
    result_keys.sort(reverse=True)
    assert result_keys == expected_keys
    assert span.get_tag(http.USER_AGENT) == expected
    mock_store_headers.assert_called()


@mock.patch("ddtrace._trace.http_meta._store_headers")
def test_set_http_meta_case_sensitive_headers(mock_store_headers, span, int_config):
    int_config.myint.http._header_tags = {"enabled": True}
    trace_utils.set_http_meta(
        span, int_config.myint, request_headers={"USER-AGENT": "dd-agent/1.0.0"}, headers_are_case_sensitive=True
    )
    result_keys = list(span.get_tags().keys())
    result_keys.sort(reverse=True)
    assert result_keys == ["runtime-id", http.USER_AGENT]
    assert span.get_tag(http.USER_AGENT) == "dd-agent/1.0.0"
    mock_store_headers.assert_called()


@mock.patch("ddtrace._trace.http_meta._store_headers")
def test_set_http_meta_case_sensitive_headers_notfound(mock_store_headers, span, int_config):
    int_config.myint.http._header_tags = {"enabled": True}
    trace_utils.set_http_meta(
        span, int_config.myint, request_headers={"USER-AGENT": "dd-agent/1.0.0"}, headers_are_case_sensitive=False
    )
    result_keys = list(span.get_tags().keys())
    result_keys.sort(reverse=True)
    assert result_keys == ["runtime-id"]
    assert not span.get_tag(http.USER_AGENT)
    mock_store_headers.assert_called()


ALL_IP_HEADERS = (
    ("x-forwarded-for", "1.1.1.1"),
    ("x-real-ip", "2.2.2.2"),
    ("true-client-ip", "3.3.3.3"),
    ("x-client-ip", "4.4.4.4"),
    ("forwarded", 'by=1.2.3.4;for="5.5.5.5:2000";host=test.zouzou.ncom'),
    ("forwarded-for", "6.6.6.6"),
    ("x-cluster-client-ip", "7.7.7.7"),
    ("fastly-client-ip", "8.8.8.8"),
    ("cf-connecting-ip", "9.9.9.9"),
    ("cf-connecting-ipv6", "10.10.10.10"),
)

# testing priority order
ALL_TESTS = [
    ["", dict(ALL_IP_HEADERS[-1 : -i - 2 : -1]), ALL_IP_HEADERS[-1 - i][1]] for i in range(len(ALL_IP_HEADERS))
]

# expected value for forwarded is extracted from for
ALL_TESTS[5][2] = "5.5.5.5"


@pytest.mark.parametrize(
    "header_env_var,headers_dict,expected",
    [
        (
            "",
            {"x-forwarded-for": "8.8.8.8"},
            "8.8.8.8",
        ),
        (
            "",
            {"x-forwarded-for": "8.8.8.8,127.0.0.1"},
            "8.8.8.8",
        ),
        (
            "",
            {"x-forwarded-for": "192.168.144.2"},
            "192.168.144.2",
        ),
        (
            "",
            {"x-forwarded-for": "127.0.0.1"},
            "127.0.0.1",
        ),
        (
            "",
            {"x-forwarded-for": "192.168.1.14,8.8.8.8,127.0.0.1"},
            "8.8.8.8",
        ),
        (
            "",
            {"x-forwarded-for": "192.168.1.14,127.0.0.1"},
            "192.168.1.14",
        ),
        ("", {"x-forwarded-for": "foobar"}, ""),
        ("x-real-ip", {"x-forwarded-for": "4.4.8.8"}, ""),
        ("x-real-ip", {"x-real-ip": "8.8.8.8"}, "8.8.8.8"),
        (
            "x-real-ip",
            {"x-forwarded-for": "4.4.4.4", "x-real-ip": "8.8.4.4"},
            "8.8.4.4",
        ),
        (
            "",
            {"forwarded": 'by=1.2.3.4;for="[9f7b:5e67:5472:4464:90b0:6b0a:9aa6:f9dc]:2000";host=test.zouzou.ncom'},
            "9f7b:5e67:5472:4464:90b0:6b0a:9aa6:f9dc",
        ),
        (
            "",
            {"forwarded": 'by=1.2.3.4;for="[9f7b:5e67:5472:4464:90b0:6b0a:9aa6:f9dc]";host=test.zouzou.ncom'},
            "9f7b:5e67:5472:4464:90b0:6b0a:9aa6:f9dc",
        ),
        (
            "",
            {"forwarded": 'by=1.2.3.4;for="3.3.3.3:1321";host=test.zouzou.ncom'},
            "3.3.3.3",
        ),
        (
            "",
            {"forwarded": 'by=1.2.3.4;For="3.3.3.3";host=test.zouzou.ncom'},
            "3.3.3.3",
        ),
        (
            "",
            {"forwarded": "by=1.2.3.4;FOR=3.3.3.3;host=test.zouzou.ncom"},
            "3.3.3.3",
        ),
        (
            "",
            {"forwarded": "by=1.2.3.4;FOR=127.0.0.1;host=test.zouzou.ncom, For=4.5.6.7, For=5.6.7.8"},
            "4.5.6.7",
        ),
        (
            "",
            {"x-forwarded-for": "127.0.0.1, 3.4.5.6"},
            "3.4.5.6",
        ),
        (
            "",
            {
                "forwarded": "by=1.2.3.4;FOR=127.0.0.3;host=test.zouzou.ncom,"
                " by=1.2.3.4;FOR=127.0.0.4, by=1.2.3.4;FOR=127.0.0.5"
            },
            "127.0.0.3",
        ),
    ]
    + ALL_TESTS,
)
def test_get_request_header_ip(header_env_var, headers_dict, expected, span):
    with override_global_config(dict(_asm_enabled=True, _client_ip_header=header_env_var)):
        ip = trace_utils._get_request_header_client_ip(headers_dict, None, False)
        assert ip == expected


@pytest.mark.parametrize(
    "headers_dict,peer_ip,expected",
    [
        # Public IP in headers should be selected
        (
            {"x-forwarded-for": "8.8.8.8"},
            "127.0.0.1",
            "8.8.8.8",
        ),
        # Public IP in headers only should be selected
        (
            {"x-forwarded-for": "8.8.8.8"},
            "",
            "8.8.8.8",
        ),
        # Public peer IP, get preferred over loopback IP in headers
        (
            {"x-forwarded-for": "127.0.0.1"},
            "8.8.8.8",
            "8.8.8.8",
        ),
        # Public peer IP, get preferred over private IP in headers
        (
            {"x-forwarded-for": "192.168.1.1"},
            "8.8.8.8",
            "8.8.8.8",
        ),
        # Public IP on both, headers selected
        (
            {"x-forwarded-for": "8.8.8.8"},
            "8.8.4.4",
            "8.8.8.8",
        ),
        # Empty header IP, peer should be selected
        (
            {"x-forwarded-for": ""},
            "8.8.4.4",
            "8.8.4.4",
        ),
        # Empty header IP, peer should be selected even if loopback
        (
            {"x-forwarded-for": ""},
            "127.0.0.1",
            "127.0.0.1",
        ),
        # Empty headers, peer should be selected even if loopback
        (
            {},
            "127.0.0.1",
            "127.0.0.1",
        ),
        # None headers, peer should be selected even if loopback
        (
            None,
            "127.0.0.1",
            "127.0.0.1",
        ),
        # None everything, empty IP returned
        (
            None,
            None,
            "",
        ),
        # None headers, invalid peer IP, empty IP returned
        (
            None,
            "invalid",
            "",
        ),
        # Both invalid, empty IP returned
        (
            {"x-forwarded-for": "invalid"},
            "invalid",
            "",
        ),
        # Invalid IP in headers, peer ip should be selected even if loopback
        (
            {"x-forwarded-for": "invalid"},
            "127.0.0.1",
            "127.0.0.1",
        ),
    ],
)
def test_get_request_header_client_ip_peer_ip_selection(headers_dict, peer_ip, expected):
    ip = _get_request_header_client_ip(headers_dict, peer_ip, True)
    assert ip == expected


@pytest.mark.parametrize(
    "configured_header,header_lines,expected",
    [
        (None, [("X-Forwarded-For", "1.1.1.1"), ("x-forwarded-for", "10.0.0.1, 8.8.8.8")], "1.1.1.1"),
        (
            None,
            [("X-Forwarded-For", "10.0.0.1"), ("X-Real-Ip", "4.4.4.4"), ("X-Forwarded-For", "10.0.0.2")],
            "10.0.0.1",
        ),
        (
            None,
            [("X-Forwarded-For", "8.8.8.8"), ("X_Forwarded_For", "1.1.1.1"), ("x-forwarded-for", "4.4.4.4")],
            "1.1.1.1",
        ),
        (
            None,
            [("X_Forwarded_For", "8.8.8.8"), ("X-Forwarded-For", "1.1.1.1"), ("x_forwarded_for", "4.4.4.4")],
            "1.1.1.1",
        ),
        ("X-Use-This", [("X-Use-This", "8.8.8.8"), ("X-Forwarded-For", "1.1.1.1")], "8.8.8.8"),
        ("X-Use-This", [("x_use_this", "8.8.8.8")], "8.8.8.8"),
        ("X-Use-This", [("x_use_this", "8.8.8.8"), ("X-Use-This", "4.4.4.4")], "4.4.4.4"),
        ("X-Use-This", [("x_use_this", "8.8.8.8"), ("X_Use_This", "1.1.1.1")], ""),
    ],
)
def test_get_request_header_client_ip_repeated_and_respelled_header_lines(configured_header, header_lines, expected):
    headers = wsgiref.headers.Headers(header_lines)
    with override_global_config(dict(_client_ip_header=configured_header)):
        assert _get_request_header_client_ip(headers, "127.0.0.1", True) == expected


def test_set_http_meta_headers_ip_asm_disabled_env_default_false(span, int_config):
    with override_global_config(dict(_asm_enabled=False)):
        int_config.myint.http._header_tags = {"enabled": True}
        assert int_config.myint.is_header_tracing_configured is True
        trace_utils.set_http_meta(
            span,
            int_config.myint,
            request_headers={"x-real-ip": "8.8.8.8"},
            peer_ip="9.9.9.9",
        )
        result_keys = list(span.get_tags().keys())
        result_keys.sort(reverse=True)
        assert result_keys == ["runtime-id"]


def test_set_http_meta_headers_ip_asm_disabled_env_false(span, int_config):
    with override_global_config(dict(_asm_enabled=False, _retrieve_client_ip=False)):
        int_config.myint.http._header_tags = {"enabled": True}
        assert int_config.myint.is_header_tracing_configured is True
        trace_utils.set_http_meta(
            span,
            int_config.myint,
            request_headers={"x-real-ip": "8.8.8.8"},
            peer_ip="9.9.9.9",
        )
        result_keys = list(span.get_tags().keys())
        result_keys.sort(reverse=True)
        assert result_keys == ["runtime-id"]


def test_set_http_meta_headers_ip_asm_disabled_env_true(span, int_config):
    with override_global_config(dict(_asm_enabled=False, _retrieve_client_ip=True)):
        int_config.myint.http._header_tags = {"enabled": True}
        assert int_config.myint.is_header_tracing_configured is True
        trace_utils.set_http_meta(
            span,
            int_config.myint,
            request_headers={"x-real-ip": "8.8.8.8"},
            peer_ip="9.9.9.9",
        )
        result_keys = list(span.get_tags().keys())
        result_keys.sort(reverse=True)
        assert result_keys == ["runtime-id", "network.client.ip", http.CLIENT_IP]
        assert span.get_tag(http.CLIENT_IP) == "8.8.8.8"
        assert span.get_tag("network.client.ip") == "9.9.9.9"


def test_ip_subnet_regression():
    del_ip = "1.2.3.4/32"
    req_ip = "10.2.3.4"

    del_ip = ensure_text(del_ip)
    req_ip = ensure_text(req_ip)

    assert not ip_network(req_ip).subnet_of(ip_network(del_ip))


@mock.patch("ddtrace._trace.http_meta._store_headers")
@pytest.mark.parametrize(
    "user_agent_value, expected_keys ,expected",
    [
        ("ㄲㄴㄷㄸ", ["runtime-id", http.USER_AGENT], "ㄲㄴㄷㄸ"),
        (b"", ["runtime-id"], None),
    ],
)
def test_set_http_meta_headers_useragent_tracing_disabled(
    mock_store_headers, user_agent_value, expected_keys, expected, span, int_config
):
    assert int_config.myint.is_header_tracing_configured is False
    trace_utils.set_http_meta(
        span,
        int_config.myint,
        request_headers={"user-agent": user_agent_value},
    )

    result_keys = list(span.get_tags().keys())
    result_keys.sort(reverse=True)
    assert result_keys == expected_keys
    assert span.get_tag(http.USER_AGENT) == expected
    mock_store_headers.assert_not_called()


@mock.patch("ddtrace._trace.http_meta.log")
@pytest.mark.parametrize(
    "val, bad",
    [
        ("asdf", True),
        (object(), True),
        ("234", False),
        ("100.0", True),
        ("-123", False),
    ],
)
def test_bad_http_code(mock_log, span, int_config, val, bad):
    trace_utils.set_http_meta(span, int_config, status_code=val)
    if bad:
        assert http.STATUS_CODE not in span.get_tags()
        mock_log.debug.assert_called_once_with("failed to convert http status code %r to int", val)
    else:
        assert span.get_tag(http.STATUS_CODE) == str(val)


@pytest.mark.parametrize(
    "props,default,expected",
    (
        # Not configured, take the default
        ({}, None, False),
        ({}, False, False),
        ({}, True, True),
        # _enabled only, take provided value
        ({"distributed_tracing_enabled": True}, None, True),
        ({"distributed_tracing_enabled": True}, False, True),
        ({"distributed_tracing_enabled": True}, True, True),
        ({"distributed_tracing_enabled": None}, None, False),
        ({"distributed_tracing_enabled": None}, True, True),
        ({"distributed_tracing_enabled": None}, False, False),
        ({"distributed_tracing_enabled": False}, None, False),
        ({"distributed_tracing_enabled": False}, False, False),
        ({"distributed_tracing_enabled": False}, True, False),
        # non-_enabled only, take provided value
        ({"distributed_tracing": True}, None, True),
        ({"distributed_tracing": True}, False, True),
        ({"distributed_tracing": True}, True, True),
        ({"distributed_tracing": None}, None, False),
        ({"distributed_tracing": None}, True, True),
        ({"distributed_tracing": None}, False, False),
        ({"distributed_tracing": False}, None, False),
        ({"distributed_tracing": False}, False, False),
        ({"distributed_tracing": False}, True, False),
        # Prefer _enabled value
        ({"distributed_tracing_enabled": True, "distributed_tracing": False}, None, True),
        ({"distributed_tracing_enabled": True, "distributed_tracing": True}, None, True),
        ({"distributed_tracing_enabled": True, "distributed_tracing": None}, None, True),
        ({"distributed_tracing_enabled": None, "distributed_tracing": True}, None, True),
        ({"distributed_tracing_enabled": None, "distributed_tracing": None}, None, False),
        ({"distributed_tracing_enabled": None, "distributed_tracing": None}, False, False),
        ({"distributed_tracing_enabled": None, "distributed_tracing": None}, True, True),
        ({"distributed_tracing_enabled": False, "distributed_tracing": True}, None, False),
        ({"distributed_tracing_enabled": False, "distributed_tracing": False}, None, False),
    ),
)
def test_distributed_tracing_enabled(int_config, props, default, expected):
    kwargs = {}
    if default is not None:
        kwargs["default"] = default

    for key, value in props.items():
        int_config.myint[key] = value

    assert trace_utils.distributed_tracing_enabled(int_config.myint, **kwargs) == expected, (props, default, expected)


def test_activate_distributed_headers_enabled(int_config, tracer):
    int_config.myint["distributed_tracing_enabled"] = True
    headers = {
        HTTP_HEADER_PARENT_ID: "12345",
        HTTP_HEADER_TRACE_ID: "678910",
    }
    trace_utils.activate_distributed_headers(tracer, int_config=int_config.myint, request_headers=headers)
    context = tracer.context_provider.active()
    assert context.trace_id == 678910
    assert context.span_id == 12345

    trace_utils.activate_distributed_headers(
        tracer, int_config=int_config.myint, request_headers=headers, override=True
    )
    context = tracer.context_provider.active()
    assert context.trace_id == 678910
    assert context.span_id == 12345


def test_activate_distributed_headers_disabled(int_config, tracer):
    int_config.myint["distributed_tracing_enabled"] = False
    headers = {
        HTTP_HEADER_PARENT_ID: "12345",
        HTTP_HEADER_TRACE_ID: "678910",
    }
    trace_utils.activate_distributed_headers(tracer, int_config=int_config.myint, request_headers=headers)
    assert tracer.context_provider.active() is None

    trace_utils.activate_distributed_headers(
        tracer, int_config=int_config.myint, request_headers=headers, override=False
    )
    assert tracer.context_provider.active() is None


def test_activate_distributed_headers_no_headers(int_config, tracer):
    int_config.myint["distributed_tracing_enabled"] = True

    trace_utils.activate_distributed_headers(tracer, int_config=int_config.myint, request_headers=None)
    assert tracer.context_provider.active() is None


@mock.patch.object(HTTPPropagator, "extract", return_value=None)
def test_activate_distributed_headers_missing_headers(int_config, tracer):
    # Verify that when HTTPPropagator.extract returns None (no incoming headers),
    # activate_distributed_headers returns early without error and leaves the tracer’s context empty.
    int_config.myint["distributed_tracing_enabled"] = True
    trace_utils.activate_distributed_headers(tracer, int_config=int_config.myint, request_headers=None, override=True)
    assert tracer.context_provider.active() is None


def test_activate_distributed_headers_override_true(int_config, tracer):
    int_config.myint["distributed_tracing_enabled"] = False
    headers = {
        HTTP_HEADER_PARENT_ID: "12345",
        HTTP_HEADER_TRACE_ID: "678910",
    }
    trace_utils.activate_distributed_headers(
        tracer, int_config=int_config.myint, request_headers=headers, override=True
    )
    context = tracer.context_provider.active()
    assert context.trace_id == 678910
    assert context.span_id == 12345


def test_activate_distributed_headers_override_false(int_config, tracer):
    int_config.myint["distributed_tracing_enabled"] = True
    headers = {
        HTTP_HEADER_PARENT_ID: "12345",
        HTTP_HEADER_TRACE_ID: "678910",
    }
    trace_utils.activate_distributed_headers(
        tracer, int_config=int_config.myint, request_headers=headers, override=False
    )
    assert tracer.context_provider.active() is None


def test_activate_distributed_headers_existing_context(int_config, tracer):
    int_config.myint["distributed_tracing_enabled"] = True

    headers = {
        HTTP_HEADER_PARENT_ID: "12345",
        HTTP_HEADER_TRACE_ID: "678910",
    }

    ctx = Context(trace_id=678910, span_id=823923)  # Note: Span id is different
    tracer.context_provider.activate(ctx)

    trace_utils.activate_distributed_headers(tracer, int_config=int_config.myint, request_headers=headers)
    assert tracer.context_provider.active() == ctx


def test_activate_distributed_headers_existing_context_different_trace_id(int_config, tracer):
    int_config.myint["distributed_tracing_enabled"] = True

    headers = {
        HTTP_HEADER_PARENT_ID: "12345",
        HTTP_HEADER_TRACE_ID: "678910",
    }

    ctx = Context(trace_id=3473873, span_id=678308)  # Note: Trace id is different
    tracer.context_provider.activate(ctx)

    trace_utils.activate_distributed_headers(tracer, int_config=int_config.myint, request_headers=headers)
    new_ctx = tracer.context_provider.active()
    assert new_ctx != ctx
    assert new_ctx is not None
    assert new_ctx.trace_id == 678910
    assert new_ctx.span_id == 12345


@pytest.mark.parametrize("otel_semantics", [False, True])
@pytest.mark.parametrize("client", [False, True])
@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("capture_url_query", [False, True])
@pytest.mark.parametrize("override", [None, False, True])
@pytest.mark.parametrize("query_in_url", [False, True])
def test_http_query_string_override(otel_semantics, client, configured, capture_url_query, override, query_in_url):
    cfg = Config()
    cfg._http.trace_query_string = not configured
    integration_config = IntegrationConfig(cfg, "query_override")
    integration_config.http.trace_query_string = configured
    integration_config.http_tag_query_string = capture_url_query
    span = Span("http.request", span_type="http" if client else "web")
    span._set_attribute("span.kind", "client" if client else "server")
    query = "page=2"
    url = "http://example.com/search?" + query
    enabled = configured if override is None else override

    with override_global_config({"_otel_trace_semantics_enabled": otel_semantics}):
        trace_utils.set_http_meta(
            span,
            integration_config,
            url=url if query_in_url else "http://example.com/search",
            query=query,
            trace_query_string=override,
        )

    if not otel_semantics:
        assert span.get_tag(http.QUERY_STRING) == (query if enabled else None)
        assert span.get_tag(http.URL) == (url if capture_url_query else "http://example.com/search")
    elif client:
        expected_capture = capture_url_query or configured if override is None else override
        assert span.get_tag("url.full") == (url if expected_capture else "http://example.com/search")
        assert span.get_tag("url.query") is None
    else:
        expected_capture = capture_url_query or configured if override is None else override
        assert span.get_tag("url.query") == (query if expected_capture else None)
    assert integration_config.trace_query_string is configured
    assert cfg._http.trace_query_string is not configured


@pytest.mark.parametrize("query", [None, "", "page=3"])
@pytest.mark.parametrize("tagged_separately", [False, True])
def test_http_query_string_separate_tagging_preserves_url_fallback(query, tagged_separately):
    cfg = Config()
    integration_config = IntegrationConfig(cfg, "query_fallback")
    integration_config.http_tag_query_string = True
    span = Span("http.request", span_type="web")
    with override_global_config({"_otel_trace_semantics_enabled": True}):
        trace_utils.set_http_meta(
            span,
            integration_config,
            url="http://example.com/search?page=2",
            query=query,
            query_tagged_separately=tagged_separately,
        )
    expected = None if query == "" or (query is None and tagged_separately) else query or "page=2"
    assert span.get_tag("url.query") == expected


def test_sanitized_url_in_http_meta(span, int_config):
    FULL_URL = "http://example.com/search?q=test+query#frag?ment"
    STRIPPED_URL = "http://example.com/search#frag?ment"

    int_config.http_tag_query_string = False
    trace_utils.set_http_meta(
        span,
        int_config,
        method="GET",
        url=FULL_URL,
        status_code=200,
    )
    assert span.get_tag(http.URL) == STRIPPED_URL

    int_config.http_tag_query_string = True
    trace_utils.set_http_meta(
        span,
        int_config,
        method="GET",
        url=FULL_URL,
        status_code=200,
    )
    assert span.get_tag(http.URL) == FULL_URL


@pytest.mark.subprocess(env={"DD_TRACE_OBFUSCATION_QUERY_STRING_REGEXP": ""})
def test_url_in_http_with_empty_obfuscation_regex():
    from ddtrace import config
    from ddtrace.contrib.internal.trace_utils import set_http_meta
    from ddtrace.ext import http
    from ddtrace.internal.settings.integration import IntegrationConfig
    from ddtrace.trace import tracer

    assert config._obfuscation_query_string_pattern.pattern == b"", config._obfuscation_query_string_pattern

    SENSITIVE_URL = "http://weblog:7777/?application_key=123"
    config.myint = IntegrationConfig(config, "myint")
    with tracer.trace("s") as span:
        set_http_meta(
            span,
            config.myint,
            method="GET",
            url=SENSITIVE_URL,
            status_code=200,
        )
        assert span.get_tag(http.URL) == SENSITIVE_URL


# TODO(munir): Remove this test when global_query_string_obfuscation_disabled is removed
@pytest.mark.subprocess(env={"DD_TRACE_OBFUSCATION_QUERY_STRING_REGEXP": ""})
def test_url_in_http_with_obfuscation_enabled_and_empty_regex():
    # Test that query strings are not added to urls when the obfuscation regex is an empty string
    # and obfuscation is enabled (not disabled xD)
    from ddtrace import config
    from ddtrace.contrib.internal.trace_utils import set_http_meta
    from ddtrace.ext import http
    from ddtrace.internal.settings.integration import IntegrationConfig
    from ddtrace.trace import tracer

    # assert obfuscation is disabled when the regex is an empty string
    assert config._global_query_string_obfuscation_disabled is True
    assert config._obfuscation_query_string_pattern is not None

    # Enable obfucation with an empty regex
    config._global_query_string_obfuscation_disabled = False

    config.myint = IntegrationConfig(config, "myint")
    with tracer.trace("s") as span:
        set_http_meta(
            span,
            config.myint,
            method="GET",
            url="http://weblog:7777/?application_key=123",
            status_code=200,
        )
        assert span.get_tag(http.URL) == "http://weblog:7777/", span._get_str_attributes()


@pytest.mark.parametrize(
    "regex, query, redacted_query",
    (
        (None, "token=03cb9f67dbbc4cb8b963629951e10934&q=query", "<redacted>&q=query"),
        (None, "jwt=eyJa.eyJb", "jwt=<redacted>"),
        (DD_TRACE_OBFUSCATION_QUERY_STRING_REGEXP_DEFAULT, "jwt=eyJa.eyJb", "jwt=<redacted>"),
        ("(?P<dd_delimiter>password=[^&]+)", "password=secret", "<redacted>"),
    ),
)
def test_url_in_http_meta(span, int_config, monkeypatch, regex, query, redacted_query):
    if regex is not None:
        monkeypatch.setenv("DD_TRACE_OBFUSCATION_QUERY_STRING_REGEXP", regex)
        cfg = Config()
        monkeypatch.setattr(config, "_obfuscation_query_string_pattern", cfg._obfuscation_query_string_pattern)
        monkeypatch.setattr(
            config, "_query_string_obfuscation_preserve_delimiter", cfg._query_string_obfuscation_preserve_delimiter
        )
    SENSITIVE_QS_URL = "http://example.com/search?" + query + "#frag?ment"
    REDACTED_URL = "http://example.com/search?" + redacted_query + "#frag?ment"
    STRIPPED_URL = "http://example.com/search#frag?ment"

    int_config.http_tag_query_string = True
    with override_global_config({"_global_query_string_obfuscation_disabled": False}):
        trace_utils.set_http_meta(
            span,
            int_config,
            method="GET",
            url=SENSITIVE_QS_URL,
            status_code=200,
        )
        assert span.get_tag(http.URL) == REDACTED_URL
    with override_global_config({"_global_query_string_obfuscation_disabled": True}):
        trace_utils.set_http_meta(
            span,
            int_config,
            method="GET",
            url=SENSITIVE_QS_URL,
            status_code=200,
        )
        assert span.get_tag(http.URL) == SENSITIVE_QS_URL

    int_config.http_tag_query_string = False
    with override_global_config({"_global_query_string_obfuscation_disabled": False}):
        trace_utils.set_http_meta(
            span,
            int_config,
            method="GET",
            url=SENSITIVE_QS_URL,
            status_code=200,
        )
        assert span.get_tag(http.URL) == STRIPPED_URL
    with override_global_config({"_global_query_string_obfuscation_disabled": True}):
        trace_utils.set_http_meta(
            span,
            int_config,
            method="GET",
            url=SENSITIVE_QS_URL,
            status_code=200,
        )
        assert span.get_tag(http.URL) == STRIPPED_URL


def test_redacted_url_in_http_meta(span, int_config):
    SENSITIVE_QS_URL = "http://example.com/search?token=03cb9f67dbbc4cb8b963629951e10934&q=query#frag?ment"
    STRIPPED_URL = "http://example.com/search#frag?ment"
    REDACTED_QS_URL = "http://example.com/search?<redacted>&q=query#frag?ment"

    int_config.http_tag_query_string = False
    trace_utils.set_http_meta(
        span,
        int_config,
        method="GET",
        url=SENSITIVE_QS_URL,
        status_code=200,
    )
    assert span.get_tag(http.URL) == STRIPPED_URL

    int_config.http_tag_query_string = True
    trace_utils.set_http_meta(
        span,
        int_config,
        method="GET",
        url=SENSITIVE_QS_URL,
        status_code=200,
    )
    assert span.get_tag(http.URL) == REDACTED_QS_URL


def test_redacted_query_string_as_argument_in_http_meta(span, int_config):
    BASE_URL = "http://example.com/search"
    SENSITIVE_QS = "token=03cb9f67dbbc4cb8b963629951e10934&q=query"
    REDACTED_QS = "<redacted>&q=query"
    FRAGMENT = "frag?ment"
    SENSITIVE_URL = BASE_URL + "?" + SENSITIVE_QS + "#" + FRAGMENT
    REDACTED_URL = BASE_URL + "?" + REDACTED_QS + "#" + FRAGMENT
    STRIPPED_URL = BASE_URL + "#" + FRAGMENT

    int_config.myint.http_tag_query_string = False
    trace_utils.set_http_meta(
        span,
        int_config.myint,
        method="GET",
        url=SENSITIVE_URL,
        query=SENSITIVE_QS,
        status_code=200,
    )
    assert span.get_tag(http.URL) == STRIPPED_URL

    int_config.myint.http_tag_query_string = True
    trace_utils.set_http_meta(
        span,
        int_config.myint,
        method="GET",
        url=SENSITIVE_URL,
        query=SENSITIVE_QS,
        status_code=200,
    )
    assert span.get_tag(http.URL) == REDACTED_URL


@mock.patch("ddtrace.internal.utils.http.redact_query_string")
def test_empty_query_string_in_http_meta_should_not_call_redact_function(mock_redact_query_string, span, int_config):
    URL = "http://example.com/search#frag?ment"
    EMPTY_QS = ""
    NONE_QS = None

    int_config.myint.http_tag_query_string = True
    trace_utils.set_http_meta(
        span,
        int_config.myint,
        method="GET",
        url=URL,
        status_code=200,
    )
    mock_redact_query_string.assert_not_called()
    assert span.get_tag(http.URL) == URL

    trace_utils.set_http_meta(
        span,
        int_config.myint,
        method="GET",
        url=URL,
        query=EMPTY_QS,
        status_code=200,
    )
    mock_redact_query_string.assert_not_called()
    assert span.get_tag(http.URL) == URL

    trace_utils.set_http_meta(
        span,
        int_config.myint,
        method="GET",
        url=URL,
        query=NONE_QS,
        status_code=200,
    )
    mock_redact_query_string.assert_not_called()
    assert span.get_tag(http.URL) == URL


# This generates a list of (key, value) tuples, with values given by nested
# dictionaries
@given(
    lists(
        tuples(
            text(),
            recursive(
                none() | booleans() | floats() | text(),
                lambda children: lists(children, min_size=1) | dictionaries(text(), children, min_size=1),
                max_leaves=10,
            ),
        ),
        max_size=4,
    )
)
def test_set_flattened_tags_is_flat(items):
    """Ensure that flattening of a nested dict results in a normalized, 1-level dict"""
    span = Span("test")
    trace_utils.set_flattened_tags(span, items)
    assert isinstance(span.get_tags(), dict)
    assert not any(isinstance(v, dict) for v in span.get_tags().values())


def test_set_flattened_tags_keys():
    """Ensure expected keys in flattened dictionary"""
    d = dict(A=1, B=2, C=dict(A=3, B=4, C=dict(A=5, B=6)))
    e = dict(A=1, B=2, C_A=3, C_B=4, C_C_A=5, C_C_B=6)
    span = Span("test")
    trace_utils.set_flattened_tags(span, d.items(), sep="_")
    assert span.get_metrics() == e


def test_set_flattened_tags_exclude_policy():
    """Ensure expected keys in flattened dictionary with exclusion set"""
    d = dict(A=1, B=2, C=dict(A=3, B=4, C=dict(A=5, B=6)))
    e = dict(A=1, B=2, C_B=4)
    span = Span("test")

    trace_utils.set_flattened_tags(span, d.items(), sep="_", exclude_policy=lambda tag: tag in {"C_A", "C_C"})
    assert span.get_metrics() == e


_OTEL_SEMANTICS_SUBPROCESS_ENV = {
    "DD_TRACE_OTEL_SEMANTICS_ENABLED": "true",
    "DD_TRACE_128_BIT_TRACEID_GENERATION_ENABLED": None,
}


@pytest.mark.subprocess(env=_OTEL_SEMANTICS_SUBPROCESS_ENV)
def test_otel_semantics_client_attributes():
    from ddtrace.contrib.internal.trace_utils import set_http_meta
    from ddtrace.ext import SpanTypes
    from ddtrace.internal.settings._config import Config
    from ddtrace.internal.settings.integration import IntegrationConfig
    from tests.utils import scoped_tracer

    cfg = Config()
    cfg.myint = IntegrationConfig(cfg, "myint")
    with scoped_tracer() as tracer, tracer.start_span("http.request", span_type=SpanTypes.HTTP, activate=False) as span:
        span._set_attribute("span.kind", "client")
        set_http_meta(
            span,
            cfg.myint,
            method="POST",
            url="https://user:pass@api.example.com:8443/v1/items",
            target_host="fallback.example.com",
            status_code=201,
            request_headers={"user-agent": "client/1.0"},
        )

        assert span.get_tag("http.request.method") == "POST"
        assert span.get_tag("url.full") == "https://REDACTED:REDACTED@api.example.com:8443/v1/items"
        assert span.get_tag("server.address") == "api.example.com"
        assert span.get_metric("server.port") == 8443
        assert span.get_metric("http.response.status_code") == 201
        assert span.get_tag("user_agent.original") == "client/1.0"
        assert span.error == 0

        for datadog_tag in ("http.method", "http.url", "http.status_code", "http.useragent", "out.host"):
            assert span.get_tag(datadog_tag) is None, datadog_tag


@pytest.mark.subprocess(env=_OTEL_SEMANTICS_SUBPROCESS_ENV)
def test_otel_semantics_client_trace_query_string_keeps_obfuscated_query():
    from ddtrace.contrib.internal.trace_utils import set_http_meta
    from ddtrace.ext import SpanTypes
    from ddtrace.internal.settings._config import Config
    from ddtrace.internal.settings.integration import IntegrationConfig
    from tests.utils import scoped_tracer

    cfg = Config()
    cfg.myint = IntegrationConfig(cfg, "myint")
    cfg.myint.http_tag_query_string = False
    cfg.myint.http.trace_query_string = True
    with scoped_tracer() as tracer, tracer.start_span("http.request", span_type=SpanTypes.HTTP, activate=False) as span:
        span._set_attribute("span.kind", "client")
        set_http_meta(
            span,
            cfg.myint,
            url="https://api.example.com/search?token=leaked&page=2",
            query="token=leaked&page=2",
        )

        assert span.get_tag("url.full") == "https://api.example.com/search?<redacted>&page=2"


@pytest.mark.subprocess(env=_OTEL_SEMANTICS_SUBPROCESS_ENV)
def test_otel_semantics_client_url_redacts_password_containing_at_sign():
    from ddtrace.contrib.internal.trace_utils import set_http_meta
    from ddtrace.ext import SpanTypes
    from ddtrace.internal.settings._config import Config
    from ddtrace.internal.settings.integration import IntegrationConfig
    from tests.utils import scoped_tracer

    cfg = Config()
    cfg.myint = IntegrationConfig(cfg, "myint")
    with scoped_tracer() as tracer, tracer.start_span("http.request", span_type=SpanTypes.HTTP, activate=False) as span:
        span._set_attribute("span.kind", "client")
        set_http_meta(span, cfg.myint, url="https://user:p@ssword@api.example.com/v1/items")

        assert span.get_tag("url.full") == "https://REDACTED:REDACTED@api.example.com/v1/items"
        assert span.get_tag("server.address") == "api.example.com"


@pytest.mark.subprocess(env=_OTEL_SEMANTICS_SUBPROCESS_ENV)
def test_otel_semantics_client_default_port_from_scheme():
    from ddtrace.contrib.internal.trace_utils import set_http_meta
    from ddtrace.ext import SpanTypes
    from ddtrace.internal.settings._config import Config
    from ddtrace.internal.settings.integration import IntegrationConfig
    from tests.utils import scoped_tracer

    cfg = Config()
    cfg.myint = IntegrationConfig(cfg, "myint")
    with scoped_tracer() as tracer, tracer.start_span("http.request", span_type=SpanTypes.HTTP, activate=False) as span:
        span._set_attribute("span.kind", "client")
        set_http_meta(span, cfg.myint, url="https://api.example.com/v1/items")

        assert span.get_tag("server.address") == "api.example.com"
        assert span.get_metric("server.port") == 443


@pytest.mark.subprocess(env=_OTEL_SEMANTICS_SUBPROCESS_ENV)
def test_otel_semantics_client_method_normalization():
    from ddtrace.contrib.internal.trace_utils import set_http_meta
    from ddtrace.ext import SpanTypes
    from ddtrace.internal.settings._config import Config
    from ddtrace.internal.settings.integration import IntegrationConfig
    from tests.utils import scoped_tracer

    cfg = Config()
    cfg.myint = IntegrationConfig(cfg, "myint")
    cases = [
        ("GET", "GET", None),
        ("get", "GET", "get"),
        ("Patch", "PATCH", "Patch"),
        ("QUERY", "QUERY", None),
        ("FOO", "_OTHER", "FOO"),
        ("", "_OTHER", ""),
    ]
    for raw, expected, expected_original in cases:
        with (
            scoped_tracer() as tracer,
            tracer.start_span("http.request", span_type=SpanTypes.HTTP, activate=False) as span,
        ):
            span._set_attribute("span.kind", "client")
            set_http_meta(span, cfg.myint, method=raw)
            assert span.get_tag("http.request.method") == expected, raw
            assert span.get_tag("http.request.method_original") == expected_original, raw


@pytest.mark.subprocess(
    env={**_OTEL_SEMANTICS_SUBPROCESS_ENV, "DD_TRACE_HTTP_SERVER_ERROR_STATUSES": "500-501"},
)
def test_otel_semantics_client_uses_fixed_error_statuses():
    from ddtrace.contrib.internal.trace_utils import set_http_meta
    from ddtrace.ext import SpanTypes
    from ddtrace.internal.settings._config import Config
    from ddtrace.internal.settings.integration import IntegrationConfig
    from tests.utils import scoped_tracer

    cfg = Config()
    cfg.myint = IntegrationConfig(cfg, "myint")
    for status_code, expected in ((399, (0, None)), (400, (1, "400")), (599, (1, "599")), (600, (1, "600"))):
        with (
            scoped_tracer() as tracer,
            tracer.start_span("http.request", span_type=SpanTypes.HTTP, activate=False) as span,
        ):
            span._set_attribute("span.kind", "client")
            set_http_meta(span, cfg.myint, status_code=status_code)
            assert (span.error, span.get_tag("error.type")) == expected


@pytest.mark.subprocess(env=_OTEL_SEMANTICS_SUBPROCESS_ENV, err=None)
def test_otel_semantics_error_statuses_defaults():
    from ddtrace.contrib.internal.trace_utils import set_http_meta
    from ddtrace.ext import SpanTypes
    from ddtrace.internal.settings._config import Config
    from ddtrace.internal.settings.integration import IntegrationConfig
    from ddtrace.trace import tracer

    cfg = Config()
    cfg.myint = IntegrationConfig(cfg, "myint")

    def tag(span_type, status_code):
        with tracer.start_span("request", span_type=span_type, activate=False) as span:
            if span_type == SpanTypes.HTTP:
                span._set_attribute("span.kind", "client")
            set_http_meta(span, cfg.myint, status_code=status_code)
            return span.error, span.get_tag("error.type")

    assert tag(SpanTypes.WEB, 404) == (0, None)
    assert tag(SpanTypes.WEB, 499) == (0, None)
    assert tag(SpanTypes.WEB, 500) == (1, "500")
    assert tag(SpanTypes.HTTP, 399) == (0, None)
    assert tag(SpanTypes.HTTP, 404) == (1, "404")
    assert tag(SpanTypes.HTTP, 503) == (1, "503")
    assert tag(SpanTypes.HTTP, 302) == (0, None)
    for status_code in (599, 600, 999):
        assert tag(SpanTypes.WEB, status_code) == (1, str(status_code))
        assert tag(SpanTypes.HTTP, status_code) == (1, str(status_code))


@pytest.mark.subprocess(
    env={**_OTEL_SEMANTICS_SUBPROCESS_ENV, "DD_TRACE_HTTP_SERVER_ERROR_STATUSES": "404-412"}, err=None
)
def test_otel_semantics_server_error_statuses_configured():
    from ddtrace.contrib.internal.trace_utils import set_http_meta
    from ddtrace.ext import SpanTypes
    from ddtrace.internal.settings._config import Config
    from ddtrace.internal.settings.integration import IntegrationConfig
    from ddtrace.trace import tracer

    cfg = Config()
    cfg.myint = IntegrationConfig(cfg, "myint")
    for status_code, expected_error, expected_type in ((405, 1, "405"), (500, 0, None), (600, 0, None)):
        with tracer.start_span("web.request", span_type=SpanTypes.WEB, activate=False) as span:
            set_http_meta(span, cfg.myint, status_code=status_code)
            assert span.error == expected_error
            assert span.get_tag("error.type") == expected_type


@pytest.mark.subprocess(env=_OTEL_SEMANTICS_SUBPROCESS_ENV)
def test_otel_semantics_client_status_does_not_overwrite_exception_error_type():
    import sys

    from ddtrace.contrib.internal.trace_utils import set_http_meta
    from ddtrace.ext import SpanTypes
    from ddtrace.internal.settings._config import Config
    from ddtrace.internal.settings.integration import IntegrationConfig
    from tests.utils import scoped_tracer

    cfg = Config()
    cfg.myint = IntegrationConfig(cfg, "myint")
    with scoped_tracer() as tracer, tracer.start_span("http.request", span_type=SpanTypes.HTTP, activate=False) as span:
        span._set_attribute("span.kind", "client")
        try:
            raise ValueError("boom")
        except ValueError:
            span.set_exc_info(*sys.exc_info())
        set_http_meta(span, cfg.myint, status_code=500)

        assert span.error == 1
        assert span.get_tag("error.type") == "builtins.ValueError"


@pytest.mark.subprocess(env=dict(_OTEL_SEMANTICS_SUBPROCESS_ENV, DD_TRACE_CLIENT_IP_ENABLED="true"), err=None)
def test_otel_semantics_client_addresses_are_only_reported_on_server_spans():
    from ddtrace.contrib.internal.trace_utils import set_http_meta
    from ddtrace.ext import SpanTypes
    from ddtrace.internal.settings._config import Config
    from ddtrace.internal.settings.integration import IntegrationConfig
    from ddtrace.trace import tracer

    cfg = Config()
    cfg.myint = IntegrationConfig(cfg, "myint")
    with tracer.start_span("web.request", span_type=SpanTypes.WEB, activate=False) as server_span:
        set_http_meta(server_span, cfg.myint, peer_ip="203.0.113.7")
    assert server_span.get_tag("client.address") == "203.0.113.7"
    assert server_span.get_tag("network.peer.address") == "203.0.113.7"

    with tracer.start_span("http.request", span_type=SpanTypes.HTTP, activate=False) as client_span:
        client_span._set_attribute("span.kind", "client")
        set_http_meta(client_span, cfg.myint, peer_ip="203.0.113.7")
    assert client_span.get_tag("client.address") is None
    assert client_span.get_tag("network.peer.address") is None
    # The legacy attributes are not written either, since OTel semantics replace them.
    assert client_span.get_tag("http.client_ip") is None
    assert client_span.get_tag("network.client.ip") is None


@pytest.mark.subprocess(env=_OTEL_SEMANTICS_SUBPROCESS_ENV, err=None)
def test_otel_semantics_server_url_query_falls_back_to_url():
    from ddtrace.contrib.internal.trace_utils import set_http_meta
    from ddtrace.ext import SpanTypes
    from ddtrace.internal.settings._config import Config
    from ddtrace.internal.settings.integration import IntegrationConfig
    from ddtrace.trace import tracer

    cfg = Config()
    cfg.myint = IntegrationConfig(cfg, "myint")
    with tracer.start_span("web.request", span_type=SpanTypes.WEB, activate=False) as span:
        set_http_meta(span, cfg.myint, url="http://localhost/login?token=leaked&page=2", query=None)
        assert span.get_tag("url.query") == "<redacted>&page=2"

    with tracer.start_span("web.request", span_type=SpanTypes.WEB, activate=False) as span:
        set_http_meta(span, cfg.myint, url="http://localhost/login", query=None)
        assert span.get_tag("url.query") is None

    with tracer.start_span("web.request", span_type=SpanTypes.WEB, activate=False) as span:
        set_http_meta(span, cfg.myint, url="http://localhost/login?a=1", query="")
        assert span.get_tag("url.query") is None


@pytest.mark.subprocess(
    env={**_OTEL_SEMANTICS_SUBPROCESS_ENV, "OTEL_TRACES_EXPORTER": "otlp"},
)
def test_otel_semantics_client_numeric_attributes_typed_for_otlp():
    from ddtrace.contrib.internal.trace_utils import set_http_meta
    from ddtrace.ext import SpanTypes
    from ddtrace.internal.settings._config import Config
    from ddtrace.internal.settings.integration import IntegrationConfig
    from tests.utils import scoped_tracer

    cfg = Config()
    cfg.myint = IntegrationConfig(cfg, "myint")
    with scoped_tracer() as tracer, tracer.start_span("http.request", span_type=SpanTypes.HTTP, activate=False) as span:
        span._set_attribute("span.kind", "client")
        set_http_meta(span, cfg.myint, url="http://localhost:8080/x", status_code=200)

        assert span.get_tag("http.response.status_code") is None
        assert span.get_metric("http.response.status_code") == 200
        assert span.get_tag("server.port") is None
        assert span.get_metric("server.port") == 8080


def test_otel_client_semantics_flag_is_read_per_call(int_config):
    span = Span("http.request", span_type="http")

    with override_global_config(dict(_otel_trace_semantics_enabled=False)):
        trace_utils.set_http_meta(span, int_config.myint, method="get")
        assert span.get_tag("http.method") == "get"

    span = Span("http.request", span_type="http")
    span._set_attribute("span.kind", "client")
    with override_global_config(dict(_otel_trace_semantics_enabled=True)):
        trace_utils.set_http_meta(span, int_config.myint, method="get")
        assert span.get_tag("http.request.method") == "GET"


def test_otel_client_semantics_disabled_by_default(int_config):
    span = Span("http.request", span_type="http")
    trace_utils.set_http_meta(
        span,
        int_config.myint,
        method="GET",
        url="http://localhost:8080/users/1",
        status_code=500,
    )
    assert span.get_tag("http.method") == "GET"
    assert span.get_tag("http.url") == "http://localhost:8080/users/1"
    assert span.get_tag("http.status_code") == "500"
    for otel_name in (
        "http.request.method",
        "url.full",
        "http.response.status_code",
        "server.port",
        "error.type",
    ):
        assert span.get_tag(otel_name) is None, otel_name


@pytest.mark.parametrize("otel", [False, True])
def test_set_http_meta_response_only_preserves_request_attributes(span: Span, int_config: Config, otel: bool) -> None:
    attributes = {
        "http.method": "REDACTED",
        "http.request.method": "REDACTED",
        "http.url": "redacted",
        "url.path": "/redacted",
        "http.route": "/redacted",
        "http.client_ip": "redacted",
        "client.address": "redacted",
        "http.request.headers.x-private": "redacted",
    }
    for name, value in attributes.items():
        span._set_attribute(name, value)
    span.resource = "custom-resource"
    int_config.myint.http.trace_headers(["x-private", "x-final"])
    calls: list[tuple[object, ...]] = []

    def capture(*args: object) -> None:
        calls.append(args)

    previous_error_statuses = config._http_server.error_statuses
    config._http_server.error_statuses = "500-599"
    core.on("set_http_meta_for_asm", capture)
    try:
        with (
            override_global_config(dict(_otel_trace_semantics_enabled=otel, _retrieve_client_ip=True)),
            core.context_with_data("test.response_metadata") as ctx,
        ):
            ctx.set_item("http.request.remote_ip", "203.0.113.9")
            trace_utils.set_http_meta(
                span,
                int_config.myint,
                method="GET",
                url="http://localhost/private",
                raw_uri="/private",
                route="/private",
                query="private=value",
                request_headers={"x-private": "private"},
                peer_ip="203.0.113.8",
                status_code=503,
                status_msg="Unavailable",
                response_headers={"x-final": "response"},
                response_only=True,
            )
    finally:
        config._http_server.error_statuses = previous_error_statuses
        core.reset_listeners("set_http_meta_for_asm", capture)
    for name, value in attributes.items():
        assert span._get_attribute(name) == value, name
    assert span.resource == "custom-resource" and span.error == 1
    assert str(span._get_attribute("http.response.status_code" if otel else "http.status_code")) == "503"
    assert span.get_tag("http.status_msg") == "Unavailable"
    assert span.get_tag("http.response.headers.x-final") == "response"
    assert calls == []


@pytest.mark.parametrize("public", [False, True])
@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("enabled,standalone", [(True, False), (False, False), (False, True)])
def test_with_traced_module(public, is_async, enabled, standalone, tracer):
    module = object()
    instance = object()
    calls = []

    def wrapped(value, *, extra):
        return value + extra

    def callback(*callback_args):
        calls.append(callback_args)
        return wrapped(*callback_args[-2], **callback_args[-1])

    async def wrapped_async(*args, **kwargs):
        return wrapped(*args, **kwargs)

    async def callback_async(*callback_args):
        return callback(*callback_args)

    if public:
        decorator = public_trace_utils.with_traced_module_async if is_async else public_trace_utils.with_traced_module
    else:
        decorator = trace_utils_async.with_traced_module if is_async else trace_utils.with_traced_module

    original = wrapped_async if is_async else wrapped
    wrapper = decorator(callback_async if is_async else callback)(module)
    with (
        mock.patch.object(tracer, "enabled", enabled),
        mock.patch.object(trace_utils, "standalone_config", SimpleNamespace(apm_opt_out=standalone)),
    ):
        result = wrapper(original, instance, (2,), {"extra": 3})
        if is_async:
            result = asyncio.run(result)
    assert result == 5
    expected = (
        (module, None, original, instance, (2,), {"extra": 3})
        if public
        else (module, original, instance, (2,), {"extra": 3})
    )
    assert calls == ([expected] if enabled or standalone else [])


@pytest.mark.parametrize("helper", [trace_utils.int_service, trace_utils.ext_service])
def test_service_name_and_integration_default(helper, int_config):
    int_config.myint._default_service = "integration-default"
    assert helper(None, int_config.myint, "fallback") == "integration-default"
    int_config.myint.service_name = "configured-service"
    assert helper(None, int_config.myint, "fallback") == "configured-service"


@pytest.mark.parametrize("helper", [trace_utils.int_service, trace_utils.ext_service])
@pytest.mark.parametrize("service,expected", [("override", "override"), ("", "configured"), (None, "configured")])
def test_service_override_compatibility(helper, int_config, service, expected):
    int_config.myint.service = "configured"
    assert helper(pin=SimpleNamespace(service=service), int_config=int_config.myint, default="fallback") == expected

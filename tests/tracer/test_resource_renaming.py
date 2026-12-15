import time

import pytest

from ddtrace._trace.processor.resource_renaming import ResourceRenamingProcessor
from ddtrace.ext import SpanTypes
from ddtrace.ext import http
from ddtrace.internal.otel_semantics import http as otel_http
from ddtrace.internal.utils.endpoint import SimplifiedEndpointComputer
from ddtrace.trace import Context
from ddtrace.trace import Span
from tests.utils import override_global_config


class TestResourceRenaming:
    @pytest.mark.parametrize(
        "elem,expected",
        [
            # Integer patterns
            ("123", "{param:int}"),
            ("10", "{param:int}"),
            ("12345", "{param:int}"),
            ("0", "0"),
            ("01", "01"),
            # Integer ID patterns
            ("123.456", "{param:int_id}"),
            ("123-456-789", "{param:int_id}"),
            ("0123", "{param:int_id}"),
            # Hex patterns (require at least one digit)
            ("123ABC", "{param:hex}"),
            ("a1b2c3", "{param:hex}"),
            ("abcdef", "abcdef"),
            ("ABCDEF", "ABCDEF"),
            ("abcde", "abcde"),
            # Hex ID patterns
            ("123.ABC", "{param:hex_id}"),
            ("a1b2-c3d4", "{param:hex_id}"),
            ("abc-def", "abc-def"),
            # String patterns
            ("this_is_a_very_long_string", "{param:str}"),
            ("with%special&chars", "{param:str}"),
            ("email@domain.com", "{param:str}"),
            ("file.with.dots", "file.with.dots"),
            # No match cases
            ("users", "users"),
            ("short", "short"),
            ("xyz123", "xyz123"),
            ("with%special\nchars", "with%special\nchars"),
            ("with\nspecial%chars", "with\nspecial%chars"),
            ("a" * 25 + "\n", "a" * 25 + "\n"),
        ],
    )
    def test_compute_simplified_endpoint_path_element(self, elem, expected):
        result = SimplifiedEndpointComputer()._compute_simplified_endpoint_path_element(elem)
        assert result == expected

    def test_compute_simplified_endpoint_path_element_takes_linear_time(self):
        start = time.perf_counter()
        SimplifiedEndpointComputer()._compute_simplified_endpoint_path_element("%" * 64_000 + "\nx")
        assert time.perf_counter() - start < 1

    @pytest.mark.parametrize(
        "url,expected",
        [
            # Basic cases
            ("", "/"),
            ("http://example.com", "/"),
            ("http://example.com/", "/"),
            ("/users", "/users"),
            ("https://example.com/users", "/users"),
            # Query and fragment handling
            ("http://example.com/api/users?id=123", "/api/users"),
            ("https://example.com/users/123#section", "/users/{param:int}"),
            ("https://example.com/users/123?filter=active#top", "/users/{param:int}"),
            # Parameter replacement
            ("/users/123", "/users/{param:int}"),
            ("/users/5", "/users/5"),
            ("/users/0123", "/users/{param:int_id}"),
            ("/items/123-456", "/items/{param:int_id}"),
            ("/commits/abc123", "/commits/{param:hex}"),
            ("/sessions/deadbeef", "/sessions/deadbeef"),
            ("/items/abc123-def", "/items/{param:hex_id}"),
            ("/files/verylongfilename12345", "/files/{param:str}"),
            ("/users/user@example", "/users/{param:str}"),
            # Path limits and edge cases
            ("/a/b/c/d/e/f/g/h/i/j/k", "/a/b/c/d/e/f/g/h"),
            ("/api//v1///users//123", "/api/v1/users/{param:int}"),
            ("///////////////////////", "/"),
            # Complex mixed cases
            (
                "/api/v2/users/123/posts/abc123/comments/hello%20world",
                "/api/v2/users/{param:int}/posts/{param:hex}/comments/{param:str}",
            ),
            (
                "/12/123-456/abc123/abc-def-123/longstringthathastoomanycharacters",
                "/{param:int}/{param:int_id}/{param:hex}/{param:hex_id}/{param:str}",
            ),
            # Error cases
            (None, "/"),
        ],
    )
    def test_compute_simplified_endpoint(self, url, expected):
        result = SimplifiedEndpointComputer().from_url(url)
        assert result == expected

    def test_processor_with_route(self):
        processor = ResourceRenamingProcessor()
        span = Span("test", context=Context(), span_type=SpanTypes.WEB)
        span.set_tag(http.ROUTE, "/api/users/{id}")
        span.set_tag(http.URL, "https://example.com/api/users/123")

        processor.on_span_finish(span)
        assert span.get_tag(http.ENDPOINT) is None

    @pytest.mark.parametrize("span_type", [SpanTypes.WEB, SpanTypes.HTTP, SpanTypes.SERVERLESS])
    @pytest.mark.parametrize(
        "url,expected", [("https://example.com/api/users/123", "/api/users/{param:int}"), ("https://example.com/", "/")]
    )
    def test_processor_without_route(self, span_type, url, expected):
        processor = ResourceRenamingProcessor()
        span = Span("test", context=Context(), span_type=span_type)
        span.set_tag(http.URL, url)

        processor.on_span_finish(span)
        assert span.get_tag(http.ENDPOINT) == expected

    @pytest.mark.parametrize("span_type", [SpanTypes.WEB, SpanTypes.HTTP, SpanTypes.SERVERLESS])
    @pytest.mark.parametrize("url", [None, ""])
    @pytest.mark.parametrize("always_simplified_endpoint", [False, True])
    def test_processor_without_url(self, span_type, url, always_simplified_endpoint):
        processor = ResourceRenamingProcessor()
        span = Span("test", context=Context(), span_type=span_type)
        if url is not None:
            span.set_tag(http.URL, url)

        with override_global_config(
            dict(_trace_resource_renaming_always_simplified_endpoint=always_simplified_endpoint)
        ):
            processor.on_span_finish(span)

        assert span.get_tag(http.ENDPOINT) is None

    def test_processor_route_less_404(self):
        processor = ResourceRenamingProcessor()
        span = Span("test", context=Context(), span_type=SpanTypes.WEB)
        span.set_tag(http.URL, "https://example.com/missing")
        span.set_tag(http.STATUS_CODE, 404)

        processor.on_span_finish(span)

        assert span.get_tag(http.ENDPOINT) is None

    def test_processor_reads_semantics_flag_per_call(self):
        processor = ResourceRenamingProcessor()

        with override_global_config(dict(_otel_trace_semantics_enabled=False)):
            span = Span("test", context=Context(), span_type=SpanTypes.WEB)
            span.set_tag(http.URL, "https://example.com/datadog/123")
            processor.on_span_finish(span)
            assert span.get_tag(http.ENDPOINT) == "/datadog/{param:int}"

        with override_global_config(dict(_otel_trace_semantics_enabled=True)):
            span = Span("test", context=Context(), span_type=SpanTypes.WEB)
            span.set_tag(otel_http.URL_PATH, "/otel/123")
            processor.on_span_finish(span)
            assert span.get_tag(http.ENDPOINT) == "/otel/{param:int}"

    def test_processor_always_simplified_endpoint(self):
        processor = ResourceRenamingProcessor()
        with override_global_config(dict(_trace_resource_renaming_always_simplified_endpoint=True)):
            span = Span("test", context=Context(), span_type=SpanTypes.WEB)
            span.set_tag(http.ROUTE, "/api/users/{id}")
            span.set_tag(http.URL, "https://example.com/api/users/123")

            processor.on_span_finish(span)
        # Should use simplified endpoint even when route exists
        assert span.get_tag(http.ENDPOINT) == "/api/users/{param:int}"


@pytest.mark.subprocess(env={"DD_TRACE_OTEL_SEMANTICS_ENABLED": "true"}, err=None)
def test_processor_reads_the_otel_tag_names():
    from ddtrace._trace.processor.resource_renaming import ResourceRenamingProcessor
    from ddtrace.ext import SpanTypes
    from ddtrace.ext import http
    from ddtrace.internal.otel_semantics import http as otel_http
    from ddtrace.trace import tracer

    processor = ResourceRenamingProcessor()

    with tracer.trace("test", span_type=SpanTypes.WEB) as span:
        span.set_tag(otel_http.URL_PATH, "/api/users/123")
        span.set_tag(otel_http.RESPONSE_STATUS_CODE, 200)
        processor.on_span_finish(span)
        assert span.get_tag(http.ENDPOINT) == "/api/users/{param:int}"

    with tracer.trace("test", span_type=SpanTypes.WEB) as span:
        span.set_tag(otel_http.URL_PATH, "/missing")
        span.set_tag(otel_http.RESPONSE_STATUS_CODE, 404)
        processor.on_span_finish(span)
        assert span.get_tag(http.ENDPOINT) is None


@pytest.mark.subprocess(env={"DD_TRACE_OTEL_SEMANTICS_ENABLED": "true"})
def test_processor_reads_otel_client_span_attributes():
    from ddtrace._trace.processor.resource_renaming import ResourceRenamingProcessor
    from ddtrace.ext import SpanTypes
    from ddtrace.ext import http
    from ddtrace.internal.otel_semantics import http as otel_http
    from ddtrace.trace import Span

    processor = ResourceRenamingProcessor()

    span = Span("test", span_type=SpanTypes.HTTP)
    span._set_attribute(otel_http.URL_FULL, "https://example.com/api/users/123")
    span._set_attribute(otel_http.RESPONSE_STATUS_CODE, 200)
    processor.on_span_finish(span)
    assert span.get_tag(http.ENDPOINT) == "/api/users/{param:int}"

    span = Span("test", span_type=SpanTypes.HTTP)
    span._set_attribute(otel_http.URL_FULL, "https://example.com/missing")
    span._set_attribute(otel_http.RESPONSE_STATUS_CODE, 404)
    processor.on_span_finish(span)
    assert span.get_tag(http.ENDPOINT) is None

    span = Span("test", span_type=SpanTypes.WEB)
    span.set_tag(http.URL, "https://example.com/api/orders/456")
    processor.on_span_finish(span)
    assert span.get_tag(http.ENDPOINT) == "/api/orders/{param:int}"

    # A relative http.url set by user code drops its query and fragment like an absolute one.
    span = Span("test", span_type=SpanTypes.WEB)
    span.set_tag(http.URL, "/api/orders/456?view=full#top")
    processor.on_span_finish(span)
    assert span.get_tag(http.ENDPOINT) == "/api/orders/{param:int}"

from dataclasses import dataclass
from typing import Any

import pytest

from ddtrace import config
from ddtrace.contrib._events.web_framework import WebFrameworkRequestEvent
from ddtrace.contrib._events.web_framework import WebFrameworkResponseStartedEvent
from ddtrace.ext import http
from ddtrace.internal import core
from ddtrace.internal.core.events.web import WebRequestUpdateEvent
from ddtrace.internal.settings._config import Config
from ddtrace.internal.settings.integration import IntegrationConfig
from ddtrace.internal.span_bus import span_from_context
from tests.utils import override_global_config


@dataclass
class _NoCompletionTaggingEvent(WebFrameworkRequestEvent):
    tag_http_meta_on_end = False


@dataclass
class _NoCompletionServiceEvent(WebFrameworkRequestEvent):
    resolve_service_on_end = False


def _event(event_type: type[WebFrameworkRequestEvent] = WebFrameworkRequestEvent, **fields: Any) -> Any:
    integration_config = IntegrationConfig(Config(), "test")
    integration_config.http.trace_query_string = True
    defaults: dict[str, Any] = dict(
        http_operation="test.request",
        component="test",
        integration_config=integration_config,
        request_url="http://localhost/path",
        request_method="GET",
        query="q=1",
        request_headers={"user-agent": "agent"},
        headers_case_sensitive=True,
    )
    defaults.update(fields)
    return event_type(**defaults)


def test_request_tagged_on_start_is_not_overwritten_at_completion(test_spans: Any) -> None:
    event = _event(tag_request_on_start=True)
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        assert span.get_tag(http.METHOD) == "GET"
        assert span.get_tag(http.URL) == "http://localhost/path?q=1"
        assert span.get_tag(http.QUERY_STRING) == "q=1"
        assert span.get_tag(http.USER_AGENT) == "agent"
        span._set_attribute(http.METHOD, "OVERRIDE")
        span._set_attribute(http.URL, "http://override/")
        event.response_status_code = 200
    assert span.get_tag(http.METHOD) == "OVERRIDE"
    assert span.get_tag(http.URL) == "http://override/"
    assert span.get_tag(http.STATUS_CODE) == "200"
    assert test_spans.pop() == [span]


def test_request_is_tagged_at_completion_by_default(test_spans: Any) -> None:
    event = _event()
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        assert span.get_tag(http.URL) is None
        event.response_status_code = 200
    assert span.get_tag(http.METHOD) == "GET"
    assert span.get_tag(http.URL) == "http://localhost/path?q=1"
    assert span.get_tag(http.QUERY_STRING) == "q=1"
    assert span.get_tag(http.STATUS_CODE) == "200"
    assert test_spans.pop() == [span]


@pytest.mark.parametrize("fields", ({"resource": "GET /path"}, {"allow_default_resource": True}))
def test_completion_keeps_what_the_application_replaced_after_updates(test_spans: Any, fields: dict[str, Any]) -> None:
    event = _event(tagged_by_updates=True, **fields)
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        span.resource = "application"
        span._set_attribute(http.METHOD, "OVERRIDE")
        event.response_status_code = 200
    assert span.resource == "application"
    assert span.get_tag(http.METHOD) == "OVERRIDE"
    assert test_spans.pop() == [span]


def test_completion_keeps_the_updated_otel_resource(test_spans: Any) -> None:
    with override_global_config(dict(_otel_trace_semantics_enabled=True)):
        event = _event(tagged_by_updates=True, resource="GET /initial", request_route="/initial")
        with core.context_with_event(event) as ctx:
            span = span_from_context(ctx)
            core.dispatch_event(
                WebRequestUpdateEvent(context=ctx, resource="GET /updated", method="GET", route="/updated")
            )
            assert span.resource == "GET /updated"
            event.response_status_code = 200
    assert span.get_tag(http.ROUTE) == "/updated"
    assert span.resource == "GET /updated"
    test_spans.pop()


def test_response_tagged_on_start_is_not_overwritten_at_completion(test_spans: Any) -> None:
    event = _event(tag_response_on_start=True)
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        event.response_status_code = 201
        event.response_headers = {"content-type": "text/plain"}
        core.dispatch_event(WebFrameworkResponseStartedEvent(context=ctx))
        assert span.get_tag(http.STATUS_CODE) == "201"
        # The status can change while the response streams; completion keeps it.
        span._set_attribute(http.STATUS_CODE, "299")
        event.response_status_code = 500
    assert span.get_tag(http.STATUS_CODE) == "299"
    assert span.get_tag(http.URL) == "http://localhost/path?q=1"
    assert test_spans.pop() == [span]


def test_response_tagged_at_completion_when_response_start_was_skipped(test_spans: Any, monkeypatch: Any) -> None:
    # Pin the global server error statuses; other tests change them without restoring.
    monkeypatch.setattr(config._http_server, "error_statuses", "500-599")
    # Error and fallback paths can finish without dispatching the response-start event.
    event = _event(tag_response_on_start=True)
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        event.response_status_code = 503
    assert span.get_tag(http.STATUS_CODE) == "503"
    assert span.error == 1
    assert test_spans.pop() == [span]


def test_response_started_is_tagged_in_owning_context(test_spans: Any) -> None:
    seen = []

    def listener(*_: Any) -> None:
        seen.append(core.current)

    core.on("set_http_meta_for_asm", listener)
    try:
        event = _event(tag_response_on_start=True)
        with core.context_with_event(event) as ctx:
            event.response_status_code = 200
            with core.context_with_data("other.request") as other:
                core.dispatch_event(WebFrameworkResponseStartedEvent(context=ctx))
                # The other request's context is current again afterwards.
                assert core.current is other
        assert seen and seen[0] is ctx
        assert event.response_tagged_on_start
    finally:
        core.reset_listeners("set_http_meta_for_asm", listener)
    test_spans.pop()


def test_response_started_is_ignored_without_opt_in(test_spans: Any) -> None:
    event = _event()
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        event.response_status_code = 201
        core.dispatch_event(WebFrameworkResponseStartedEvent(context=ctx))
        assert span.get_tag(http.STATUS_CODE) is None
        assert not event.response_tagged_on_start
        event.response_status_code = 500
    # Completion tags the final status.
    assert span.get_tag(http.STATUS_CODE) == "500"
    assert test_spans.pop() == [span]


def test_response_started_without_span_is_ignored() -> None:
    event = _event(tag_response_on_start=True)
    ctx: core.ExecutionContext[WebFrameworkRequestEvent] = core.ExecutionContext(event.event_name, event=event)
    core.dispatch_event(WebFrameworkResponseStartedEvent(context=ctx))


def test_completion_tagging_can_be_disabled(test_spans: Any) -> None:
    event = _event(_NoCompletionTaggingEvent, resource="GET /path", additional_tags={"extra": "tag"})
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        event.response_status_code = 200
    assert span.get_tag(http.URL) is None
    assert span.get_tag(http.STATUS_CODE) is None
    # Resource and additional tags are still applied at completion.
    assert span.resource == "GET /path"
    assert span.get_tag("extra") == "tag"
    assert test_spans.pop() == [span]


@pytest.mark.parametrize(
    "event_type,expected",
    [(WebFrameworkRequestEvent, "svc"), (_NoCompletionServiceEvent, "changed")],
)
def test_completion_service_resolution(test_spans: Any, event_type: type, expected: str) -> None:
    event = _event(event_type, service="svc")
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        assert span.service == "svc"
        span.service = "changed"
    assert span.service == expected
    assert test_spans.pop() == [span]


@pytest.mark.parametrize("method", ["GET", "PROPFIND"])
def test_otel_resource_does_not_depend_on_request_tagging_time(test_spans: Any, method: str) -> None:
    resources = []
    with override_global_config(dict(_otel_trace_semantics_enabled=True)):
        for event_type, tag_request_on_start in (
            (WebFrameworkRequestEvent, False),
            (WebFrameworkRequestEvent, True),
            (_NoCompletionTaggingEvent, False),
        ):
            event = _event(event_type, request_method=method, tag_request_on_start=tag_request_on_start, resource="404")
            with core.context_with_event(event) as ctx:
                span = span_from_context(ctx)
                event.response_status_code = 404
            resources.append(span.resource)
    # Completion applies the OTel resource even when it does not pass the method to set_http_meta.
    assert resources[0] == resources[1] == resources[2]
    assert resources[0] != "404"
    test_spans.pop()

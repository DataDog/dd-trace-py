from types import TracebackType
from typing import Optional

from ddtrace import config
from ddtrace._trace._inferred_proxy import _set_inferred_proxy_tags
from ddtrace._trace.http_meta import set_http_meta
from ddtrace._trace.http_tags import is_otel_non_error_status
from ddtrace._trace.http_tags import set_instrumentation_resource
from ddtrace._trace.otel.http.resource import INSTRUMENTATION_HTTP_ROUTE
from ddtrace._trace.otel.http.resource import record_initial_instrumentation_resource
from ddtrace._trace.otel.http.tags import set_method_tag
from ddtrace._trace.otel.http.tags import set_otel_resource_for_method
from ddtrace._trace.span import Span
from ddtrace._trace.subscribers._base import TracingSubscriber
from ddtrace._trace.web_framework import WebFrameworkRequestEvent
from ddtrace._trace.web_framework import WebFrameworkResponseStartedEvent
from ddtrace.ext import http
from ddtrace.internal import core
from ddtrace.internal.core.subscriber import Subscriber
from ddtrace.internal.logger import get_logger
from ddtrace.internal.otel_semantics import http as otel_http
from ddtrace.internal.span_bus import find_span_on_context
from ddtrace.internal.span_bus import span_from_context


log = get_logger(__name__)


class WebFrameworkRequestSubscriber(TracingSubscriber[WebFrameworkRequestEvent]):
    """Shared tracing logic for web framework integrations."""

    event_names = (WebFrameworkRequestEvent.event_name,)

    @classmethod
    def on_started(cls, ctx: core.ExecutionContext[WebFrameworkRequestEvent]) -> None:
        event: WebFrameworkRequestEvent = ctx.event

        if event.allow_default_resource:
            event.set_resource = True

        if config._otel_trace_semantics_enabled and event.request_method:
            span: Span = span_from_context(ctx)
            set_method_tag(span, event.request_method)
            # Set the currently known resource before sampling; preserve span-start callback replacements.
            record_initial_instrumentation_resource(span, event.resource)
            if event.request_route:
                span._set_attribute(otel_http.ROUTE, event.request_route)
            set_otel_resource_for_method(span, event.request_method, event.request_route)

        if event.tag_request_on_start:
            _tag_http_meta(span_from_context(ctx), event, request=True, response=False)

    @classmethod
    def on_ended(
        cls,
        ctx: core.ExecutionContext[WebFrameworkRequestEvent],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        event: WebFrameworkRequestEvent = ctx.event
        status_code = event.response_status_code
        method = event.request_method

        span: Span = span_from_context(ctx)

        if (
            event.response_from_exception
            and status_code is not None
            and is_otel_non_error_status(status_code)
            and exc_info[0] is not None
        ):
            # Framework HTTP exceptions carry responses; their status determines OTel errors.
            span._ignore_exception(exc_info[0])

        # event.resource can be updated at span finish time
        if event.resource:
            set_instrumentation_resource(span, event.resource)
        elif event.set_resource and status_code is not None:
            set_instrumentation_resource(span, f"{method} {status_code}")

        _tag_http_meta(
            span,
            event,
            request=not event.tag_request_on_start,
            response=not event.response_tagged_on_start,
            route=event.request_route,
        )
        if event.tag_request_on_start and method and config._otel_trace_semantics_enabled:
            # set_http_meta derives the OTel resource from the method, which completion did not pass.
            route = (
                event.request_route
                or span._get_str_attribute(http.ROUTE)
                or span._get_ctx_item(INSTRUMENTATION_HTTP_ROUTE)
            )
            set_otel_resource_for_method(span, method, route)

        _set_inferred_proxy_tags(span, status_code)
        for tk, tv in event.additional_tags.items():
            span._set_attribute(tk, tv)


class WebFrameworkResponseStartedSubscriber(Subscriber):
    """Tag the response on the request span as soon as its status and headers are known."""

    event_names = (WebFrameworkResponseStartedEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: WebFrameworkResponseStartedEvent) -> None:
        ctx = event_instance.context
        span = find_span_on_context(ctx)
        if span is None:
            return
        # The response can start while another request's context is current. Tag in this request's
        # context so client IP lookup and AppSec listeners read its state.
        with core.activate_context(ctx):
            ctx.event.response_tagged_on_start = _tag_http_meta(span, ctx.event, request=False, response=True)


def _tag_http_meta(
    span: Span, event: WebFrameworkRequestEvent, request: bool, response: bool, route: Optional[str] = None
) -> bool:
    """Tag the request and/or response metadata of event on span. Return whether tagging succeeded."""
    response_headers = None
    if response and event.response_headers is not None:
        try:
            response_headers = dict(event.response_headers)
        except Exception:
            log.debug("%s: error reading response headers", event.integration_config.integration_name, exc_info=True)
    try:
        set_http_meta(
            span=span,
            integration_config=event.integration_config,
            # An empty method or URL means the integration tags it itself.
            method=(event.request_method or None) if request else None,
            url=(event.request_url or None) if request else None,
            query=event.query if request else None,
            trace_query_string=event.trace_query_string,
            request_headers=event.request_headers if request else None,
            peer_ip=event.peer_ip if request else None,
            status_code=event.response_status_code if response else None,
            response_headers=response_headers,
            headers_are_case_sensitive=event.headers_case_sensitive,
            route=route,
        )
    except Exception:
        log.debug("%s: error adding HTTP tags", event.integration_config.integration_name, exc_info=True)
        return False
    return True

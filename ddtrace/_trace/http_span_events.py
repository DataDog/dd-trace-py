from collections.abc import Mapping
from collections.abc import MutableMapping
from typing import Any
from typing import Optional

from ddtrace._trace.span import Span
from ddtrace.internal import core
from ddtrace.internal.core.events.http import HttpClientSpanStarted
from ddtrace.internal.core.events.http import HttpServerSpanStarted
from ddtrace.internal.settings.standalone import standalone_config
from ddtrace.trace import tracer


_HTTP_CLIENT_CONTEXTS = frozenset(("http.client.request", "httpx.request"))
_HTTP_SERVER_CONTEXTS = frozenset(
    (
        "asgi.request",
        "azure.functions.patched_route_request",
        "django.traced_get_response",
        "tornado.request",
        "web.request",
        "web.request.wsgi",
    )
)


def _tracing_enabled() -> bool:
    return bool(tracer.enabled or standalone_config.apm_opt_out)


def _is_nested(ctx: core.ExecutionContext[Any]) -> bool:
    current = ctx.parent
    while current is not None:
        if current.identifier in _HTTP_CLIENT_CONTEXTS:
            return False
        if (
            current.identifier in _HTTP_SERVER_CONTEXTS
            and not current._end_event_dispatched
            and not current.identifier == ctx.identifier == "asgi.request"
        ):
            return True
        current = current.parent
    return False


def publish_server_span(
    ctx: core.ExecutionContext[Any],
    span: Span,
    headers: Optional[Mapping[str, str]],
    is_websocket: bool = False,
    is_nested: Optional[bool] = None,
) -> None:
    if not _tracing_enabled():
        return
    if _is_nested(ctx) if is_nested is None else is_nested:
        return
    core.dispatch_event(HttpServerSpanStarted(context=ctx, span=span, headers=headers, is_websocket=is_websocket))


def publish_client_span(span: Span, headers: MutableMapping[str, str]) -> None:
    if _tracing_enabled():
        core.dispatch_event(HttpClientSpanStarted(span=span, headers=headers))

from typing import Any

from ddtrace._trace.provider import _ContextScope
from ddtrace.internal import core
from ddtrace.internal.settings._config import config


_SCOPE_KEY = "_http_context_scope"
_REQUEST_KEY = "_http_context_request"


def save_http_context(ctx: core.ExecutionContext[Any], tracer: Any, server: bool = False) -> None:
    if not config._otel_trace_semantics_enabled or (server and not ctx._dispatch_end_event):
        return
    scope = _ContextScope(tracer.context_provider)
    ctx.set_item(_SCOPE_KEY, scope)
    if not server:
        return

    request = ctx.get_item("scope")
    if request is None:
        request = ctx.get_item("environ")
    if request is None:
        event = getattr(ctx, "event", None)
        request = getattr(event, "request_headers", None)
    ctx.set_item(_REQUEST_KEY, request)

    nested = ctx.get_item("is_subapp", False)
    parent = ctx.parent
    while parent is not None and not nested:
        nested = request is not None and parent.get_item(_REQUEST_KEY) is request
        parent = parent.parent
    if not nested:
        tracer.context_provider.activate(None)


def restore_http_context(ctx: core.ExecutionContext[Any]) -> None:
    scope = ctx.get_item(_SCOPE_KEY)
    if scope is not None:
        ctx.discard_local_item(_SCOPE_KEY)
        scope.close()

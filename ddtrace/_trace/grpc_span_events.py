from collections.abc import Mapping
from typing import Any

from ddtrace._trace.http_span_events import _tracing_enabled
from ddtrace._trace.span import Span
from ddtrace.internal import core
from ddtrace.internal.core.events.grpc import GrpcClientSpanStarted
from ddtrace.internal.core.events.grpc import GrpcServerSpanEnded
from ddtrace.internal.core.events.grpc import GrpcServerSpanStarted


_CONTEXT_KEY = "grpc.server.context"


def publish_server_span(span: Span, metadata: Mapping[str, Any]) -> None:
    if core.has_listeners(GrpcServerSpanStarted.event_name) and _tracing_enabled():
        ctx: core.ExecutionContext[Any] = core.ExecutionContext("grpc.request")
        span._set_ctx_item(_CONTEXT_KEY, ctx)
        core.dispatch_event(GrpcServerSpanStarted(context=ctx, span=span, metadata=metadata))


def finish_server_span(span: Span) -> None:
    ctx = span._get_ctx_item(_CONTEXT_KEY)
    if ctx is not None:
        core.dispatch_event(GrpcServerSpanEnded(context=ctx))
    span.finish()


def publish_client_span(span: Span, method: str, metadata: list[tuple[str, Any]]) -> None:
    if core.has_listeners(GrpcClientSpanStarted.event_name) and _tracing_enabled():
        core.dispatch_event(GrpcClientSpanStarted(span=span, method=method, metadata=metadata))

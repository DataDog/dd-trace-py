from collections.abc import Mapping
from typing import Any

from ddtrace._trace.http_span_events import _tracing_enabled
from ddtrace._trace.span import Span
from ddtrace.internal import core
from ddtrace.internal.core.events.grpc import GrpcClientSpanStarted
from ddtrace.internal.core.events.grpc import GrpcServerSpanEnded
from ddtrace.internal.core.events.grpc import GrpcServerSpanStarted


def publish_server_span(span: Span, metadata: Mapping[str, Any]) -> None:
    if core.has_listeners(GrpcServerSpanStarted.event_name) and _tracing_enabled():
        core.dispatch_event(GrpcServerSpanStarted(span=span, metadata=metadata))


def finish_server_span(span: Span) -> None:
    if core.has_listeners(GrpcServerSpanEnded.event_name):
        core.dispatch_event(GrpcServerSpanEnded(span=span))
    span.finish()


def publish_client_span(span: Span, method: str, metadata: list[tuple[str, Any]]) -> None:
    if core.has_listeners(GrpcClientSpanStarted.event_name) and _tracing_enabled():
        core.dispatch_event(GrpcClientSpanStarted(span=span, method=method, metadata=metadata))

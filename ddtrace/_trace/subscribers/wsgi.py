from types import TracebackType
from typing import Optional

from ddtrace._trace.wsgi import WSGIResponseEvent
from ddtrace.internal import core
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.core.subscriber import ContextSubscriber
from ddtrace.internal.span_bus import find_span_on_context
from ddtrace.internal.span_bus import store_span_on_context
from ddtrace.trace import tracer


class WSGIResponseSubscriber(ContextSubscriber[WSGIResponseEvent]):
    """Trace a WSGI response iterable as a child of its request span."""

    event_names = (WSGIResponseEvent.event_name,)

    @classmethod
    def on_started(cls, ctx: core.ExecutionContext[WSGIResponseEvent]) -> None:
        event = ctx.event
        request_ctx = ctx.parent
        parent = find_span_on_context(request_ctx) if request_ctx is not None else None
        span = tracer.start_span(event.operation_name, child_of=parent, activate=True)
        span._set_attribute(COMPONENT, event.component)
        store_span_on_context(ctx, span)

    @classmethod
    def on_ended(
        cls,
        ctx: core.ExecutionContext[WSGIResponseEvent],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        span = find_span_on_context(ctx)
        if span is None:
            return
        try:
            _, exc_value, traceback = exc_info
            # A server closing the response early raises GeneratorExit; that is not an error.
            if exc_value is not None and not isinstance(exc_value, GeneratorExit):
                span.set_exc_info(type(exc_value), exc_value, traceback)
        finally:
            span.finish()

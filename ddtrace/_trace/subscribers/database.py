from types import TracebackType
from typing import Optional

from ddtrace._trace.events import DatabaseOperationEvent
from ddtrace._trace.subscribers._base import TracingSubscriber
from ddtrace.ext import db
from ddtrace.internal import core
from ddtrace.internal.span_bus import find_span_on_context
from ddtrace.internal.span_bus import span_from_context


class DatabaseTracingSubscriber(TracingSubscriber[DatabaseOperationEvent]):
    """Apply connection and result metadata around the shared span lifecycle."""

    event_names = (DatabaseOperationEvent.event_name,)

    @classmethod
    def on_started(cls, ctx: core.ExecutionContext[DatabaseOperationEvent]) -> None:
        event = ctx.event
        connection_tags = event.connection_tags
        if connection_tags:
            span = span_from_context(ctx)
            span.set_tags(connection_tags)
            if event.tags:
                span.set_tags(event.tags)
        elif event.tags:
            span_from_context(ctx).set_tags(event.tags)

    @classmethod
    def on_ended(
        cls,
        ctx: core.ExecutionContext[DatabaseOperationEvent],
        exc_info: tuple[Optional[type[BaseException]], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        event = ctx.event
        result = event.result
        if result is not None:
            span = find_span_on_context(ctx)
            if span is None:
                return
            if result.row_count is not None:
                span._set_attribute(db.ROWCOUNT, result.row_count)
            if result.row_number is not None:
                span._set_attribute("db.rownumber", result.row_number)
            if result.tags:
                span.set_tags(result.tags)
        elif event.row_count is not None:
            span = find_span_on_context(ctx)
            if span is not None:
                span._set_attribute(db.ROWCOUNT, event.row_count)

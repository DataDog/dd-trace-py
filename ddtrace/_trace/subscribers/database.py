from types import TracebackType
from typing import Optional

from ddtrace._trace.events import DatabaseOperationEvent
from ddtrace._trace.subscribers._base import TracingSubscriber
from ddtrace.ext import db
from ddtrace.internal import core
from ddtrace.internal.span_bus import find_span_on_context


class DatabaseTracingSubscriber(TracingSubscriber[DatabaseOperationEvent]):
    """Apply result metadata on top of the shared span lifecycle."""

    event_names = (DatabaseOperationEvent.event_name,)

    @classmethod
    def on_ended(
        cls,
        ctx: core.ExecutionContext[DatabaseOperationEvent],
        exc_info: tuple[Optional[type[BaseException]], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        span = find_span_on_context(ctx)
        if span is None:
            return
        result = ctx.event.result
        if result is not None:
            if result.row_count is not None:
                span._set_attribute(db.ROWCOUNT, result.row_count)
            if result.row_number is not None:
                span._set_attribute("db.rownumber", result.row_number)
            span.set_tags(result.tags)

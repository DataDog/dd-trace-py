from collections.abc import Sequence
from types import TracebackType
from typing import ClassVar
from typing import Generic
from typing import Optional

from ddtrace._trace.otel.http.context import restore_http_context
from ddtrace._trace.otel.http.context import save_http_context
from ddtrace._trace.subscribers._base import TracingEventType
from ddtrace._trace.subscribers._base import TracingSubscriber
from ddtrace.internal import core
from ddtrace.trace import tracer


class HttpTracingSubscriber(TracingSubscriber[TracingEventType], Generic[TracingEventType]):
    event_names: ClassVar[Sequence[str]] = ()
    server = False

    @classmethod
    def _on_context_started(cls, ctx: core.ExecutionContext[TracingEventType]) -> None:
        save_http_context(ctx, tracer, server=cls.server)
        try:
            super()._on_context_started(ctx)
        except BaseException:
            restore_http_context(ctx)
            raise

    @classmethod
    def _on_context_ended(
        cls,
        ctx: core.ExecutionContext[TracingEventType],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        try:
            super()._on_context_ended(ctx, exc_info)
        finally:
            restore_http_context(ctx)

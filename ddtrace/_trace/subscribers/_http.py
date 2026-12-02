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
from ddtrace.internal.settings._config import config


class HttpTracingSubscriber(TracingSubscriber[TracingEventType], Generic[TracingEventType]):
    event_names: ClassVar[Sequence[str]] = ()
    server = False

    if config._otel_trace_semantics_enabled:

        @classmethod
        def _on_context_started(cls, ctx: core.ExecutionContext[TracingEventType]) -> None:
            # Capture before propagation and span creation can replace the caller.
            save_http_context(ctx, core.root.get_item("tracer"), server=cls.server)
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
                # Span completion must run inside the operation being restored.
                restore_http_context(ctx)

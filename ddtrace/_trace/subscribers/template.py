from types import TracebackType
from typing import Optional

from ddtrace._trace.subscribers._base import TracingSubscriber
from ddtrace.contrib._events.template import TemplateRenderEvent
from ddtrace.internal import core
from ddtrace.internal.span_bus import span_from_context


class TemplateRenderSubscriber(TracingSubscriber[TemplateRenderEvent]):
    """Shared tracing logic for template engines."""

    event_names = (TemplateRenderEvent.event_name,)

    @classmethod
    def on_ended(
        cls,
        ctx: core.ExecutionContext[TemplateRenderEvent],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        event = ctx.event
        span = span_from_context(ctx)
        integration_name = event.integration_config.integration_name
        if event.template_name is not None:
            span.resource = event.template_name
            span._set_attribute(f"{integration_name}.template_name", event.template_name)
        if event.template_path is not None:
            span._set_attribute(f"{integration_name}.template_path", event.template_path)

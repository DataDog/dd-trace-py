from dataclasses import dataclass

from ddtrace._trace.events import TracingEvent
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.internal.core.events import event_field


@dataclass
class TemplateRenderEvent(TracingEvent):
    """A template engine loading, compiling, or rendering a template.

    Integrations that learn the resource or the tags during the call report them with ContextUpdateEvent.
    """

    span_type = SpanTypes.TEMPLATE
    span_kind = SpanKind.INTERNAL
    # Most template spans belong to the service of the request that renders them.
    resolve_service_on_end = False

    operation_name: str = event_field()
    measured: bool = event_field(default=False)

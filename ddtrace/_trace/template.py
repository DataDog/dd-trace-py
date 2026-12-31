from dataclasses import dataclass

from ddtrace._trace.events import ServiceMode
from ddtrace._trace.events import TracingEvent
from ddtrace.ext import SpanTypes
from ddtrace.internal.core.events import event_field


@dataclass
class TemplateRenderEvent(TracingEvent):
    """A template engine loading, compiling, or rendering a template.

    Integrations that learn the resource or the tags during the call report them with ContextUpdateEvent.
    """

    span_type = SpanTypes.TEMPLATE
    # Template spans have no span.kind.
    span_kind = ""

    operation_name: str = event_field()
    measured: bool = event_field(default=False)
    # Most template spans belong to the service of the request that renders them.
    service_mode: ServiceMode = event_field(default=ServiceMode.KEEP)

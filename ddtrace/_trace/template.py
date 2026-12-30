from dataclasses import dataclass
from typing import Optional

from ddtrace._trace.events import ServiceMode
from ddtrace._trace.events import TracingEvent
from ddtrace.ext import SpanTypes
from ddtrace.internal.core.events import event_field


@dataclass
class TemplateRenderEvent(TracingEvent):
    """A template engine loading, compiling, or rendering a template.

    template_name becomes the resource and the <integration>.template_name tag, and template_path the
    <integration>.template_path tag, when the operation ends. Integrations can therefore set them during the call.
    Integrations that need the resource at span start, or use other tag names, pass resource and tags instead.
    """

    event_name = "template.render"
    span_type = SpanTypes.TEMPLATE
    # Template spans have no span.kind.
    span_kind = ""

    operation_name: str = event_field()
    measured: bool = event_field(default=False)
    # Most template spans belong to the service of the request that renders them.
    service_mode: ServiceMode = event_field(default=ServiceMode.KEEP)

    template_name: Optional[str] = event_field(default=None)
    template_path: Optional[str] = event_field(default=None)

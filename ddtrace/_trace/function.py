from dataclasses import dataclass
from typing import Any
from typing import Optional

from ddtrace._trace.messaging import MessagingEvent
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.internal.core.events import event_field


@dataclass
class FunctionInvocationEvent(MessagingEvent):
    """A serverless function run by one of its triggers.

    Message triggers set the messaging fields of MessagingEvent, and HTTP triggers the http_* fields. The subscriber
    derives the resource, the function tags and the span parent from the data.
    """

    event_name = "function.invocation"

    # Override the ClassVar of TracingEvent with an instance field, since the kind depends on the trigger.
    span_type: Optional[str] = event_field(default=SpanTypes.SERVERLESS)  # type: ignore[misc]
    span_kind: str = event_field(default=SpanKind.INTERNAL)  # type: ignore[misc]  # ty: ignore[incompatible-attribute-override]
    operation_name: str = event_field()
    measured: bool = event_field(default=False)
    activate_distributed_headers: bool = event_field(default=True)

    trigger: str = event_field()
    function_name: str = event_field()
    # W3C trace context carriers of the host invocation, in order of preference. The first one that holds a valid
    # context becomes the parent of the span. The caller leaves it empty if distributed tracing is disabled.
    parent_carriers: list[dict[str, str]] = event_field(default_factory=list)

    # HTTP triggers: the request, and the value the function returned. The request headers are request_headers.
    # The subscriber reads them, so that an unexpected shape cannot break the customer's function.
    http_request: Any = event_field(default=None)
    http_response: Any = event_field(default=None)

from dataclasses import InitVar
from dataclasses import dataclass
from enum import Enum
from typing import Any
from typing import Callable
from typing import MutableMapping
from typing import Optional

from ddtrace._trace.messaging import MessagingEvent
from ddtrace.ext import SpanKind
from ddtrace.internal.core.events import event_field
from ddtrace.internal.schema import schematize_messaging_operation
from ddtrace.internal.schema.span_attribute_schema import SpanDirection


class MessagingEvents(str, Enum):
    PRODUCE = "messaging.produce"
    CONSUME = "messaging.consume"


def _span_name(messaging_operation: str, provider: Optional[str], direction: SpanDirection) -> str:
    """Schematize the operation, or keep it as a literal span name when there is no provider."""
    if provider is None:
        return messaging_operation
    return schematize_messaging_operation(messaging_operation, provider=provider, direction=direction)


@dataclass
class MessagingProducerEvent(MessagingEvent):
    event_name = MessagingEvents.PRODUCE.value
    span_kind = SpanKind.PRODUCER

    messaging_operation: InitVar[str] = event_field()
    # None keeps messaging_operation as the literal span name.
    provider: InitVar[Optional[str]] = event_field(default=None)

    def __post_init__(self, messaging_operation: str, provider: Optional[str]) -> None:
        self.operation_name = _span_name(messaging_operation, provider, SpanDirection.OUTBOUND)

    # Propagation headers are injected into distributed_headers. Clients that send several messages, or whose
    # messages need another container, set inject_headers to copy them. It gets the propagation headers only, and
    # runs only if propagation is enabled.
    distributed_headers: Optional[MutableMapping[str, Any]] = event_field(default=None)
    inject_headers: Optional[Callable[[dict[str, str]], None]] = event_field(default=None)


@dataclass
class MessagingConsumeEvent(MessagingEvent):
    event_name = MessagingEvents.CONSUME.value
    span_kind = SpanKind.CONSUMER

    # Raw headers of each message. With propagation enabled, the context of the first one is the parent, or the contexts
    # of all are span links. Messages can be added until the span finishes if they are span links.
    # Pass copies: span links are read when the span ends, after user code may have changed the headers.
    message_headers: list[dict[str, Any]] = event_field(default_factory=list)
    propagation_as_span_links: bool = event_field(default=False)
    # Whether an upstream context without ids is used too, for its baggage or its links to a trace that it restarted.
    use_context_without_ids: bool = event_field(default=False)
    # Send the trace as soon as the span finishes, for processes that exit right after it.
    flush_on_end: bool = event_field(default=False)

    messaging_operation: InitVar[str] = event_field()
    # None keeps messaging_operation as the literal span name.
    provider: InitVar[Optional[str]] = event_field(default=None)
    direction: InitVar[SpanDirection] = event_field(default=SpanDirection.PROCESSING)

    def __post_init__(self, messaging_operation: str, provider: Optional[str], direction: SpanDirection) -> None:
        self.operation_name = _span_name(messaging_operation, provider, direction)

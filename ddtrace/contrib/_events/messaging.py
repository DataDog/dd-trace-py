from dataclasses import InitVar
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING
from typing import Any
from typing import Callable
from typing import MutableMapping
from typing import Optional

from ddtrace._trace.events import TracingEvent
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.internal.core.events import event_field
from ddtrace.internal.schema import schematize_messaging_operation
from ddtrace.internal.schema.span_attribute_schema import SpanDirection


if TYPE_CHECKING:
    from ddtrace._trace.context import Context


class MessagingEvents(str, Enum):
    PRODUCE = "messaging.produce"
    CONSUME = "messaging.consume"


def _span_name(messaging_operation: str, provider: Optional[str], direction: SpanDirection) -> str:
    """Schematize the operation, or keep it as a literal span name when there is no provider."""
    if provider is None:
        return messaging_operation
    return schematize_messaging_operation(messaging_operation, provider=provider, direction=direction)


@dataclass
class MessagingEvent(TracingEvent):
    """Message data that producers and consumers share. The messaging subscribers tag the fields that are set."""

    # Override ClassVar from TracingEvent with an instance field, since some message spans have no type.
    span_type: Optional[str] = event_field(default=SpanTypes.WORKER)  # type: ignore[misc]  # ty: ignore[incompatible-attribute-override]

    # Upstream trace headers, read when activate_distributed_headers is set.
    request_headers: Optional[MutableMapping[str, Any]] = event_field(default=None)

    messaging_system: Optional[str] = event_field(default=None)
    destination: Optional[str] = event_field(default=None)
    # The messaging.operation tag, for example "send". It does not affect the span name.
    messaging_op: Optional[str] = event_field(default=None)
    # Can be set until the span finishes, for clients that learn the id from the broker.
    message_id: Optional[str] = event_field(default=None)
    batch_count: Optional[str] = event_field(default=None)

    # Contexts the span links to, for example those of batched messages. Applied when the span finishes.
    span_links: list["Context"] = event_field(default_factory=list)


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

    messaging_operation: InitVar[str] = event_field()
    # None keeps messaging_operation as the literal span name.
    provider: InitVar[Optional[str]] = event_field(default=None)
    direction: InitVar[SpanDirection] = event_field(default=SpanDirection.PROCESSING)

    def __post_init__(self, messaging_operation: str, provider: Optional[str], direction: SpanDirection) -> None:
        self.operation_name = _span_name(messaging_operation, provider, direction)

from dataclasses import dataclass
from typing import Any
from typing import Mapping
from typing import MutableMapping
from typing import Optional

from ddtrace._trace.events import TracingEvent
from ddtrace.ext import SpanTypes
from ddtrace.internal.core.events import event_field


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
    message_id: Optional[str] = event_field(default=None)
    batch_count: Optional[str] = event_field(default=None)
    # The network.destination.name tag: the broker or namespace the messages go to.
    target_name: Optional[str] = event_field(default=None)

    # Propagation carriers of related messages, for example those of a batch. Each carrier that holds a trace and
    # span id becomes a span link when the span starts, if distributed tracing is enabled.
    link_carriers: list[Mapping[str, Any]] = event_field(default_factory=list)

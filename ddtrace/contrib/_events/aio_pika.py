from dataclasses import dataclass
from enum import Enum
from typing import Any
from typing import Optional

from ddtrace._trace.events import TracingEvent
from ddtrace.contrib._events.messaging import MessagingConsumeEvent
from ddtrace.contrib._events.messaging import MessagingProducerEvent
from ddtrace.internal.core.events import event_field


class AioPikaEvents(str, Enum):
    PRODUCE = "aio_pika.produce"
    CONSUME = "aio_pika.consume"


@dataclass
class AioPikaEvent(TracingEvent):
    """Raw aio-pika request data. Subscribers derive span tags and resource names from it."""

    exchange: Optional[str] = event_field(default=None)
    routing_key: Optional[str] = event_field(default=None)
    queue: Optional[str] = event_field(default=None)
    destination: str = event_field(default="")
    messaging_op: str = event_field(default="")
    message_id: Optional[str] = event_field(default=None)
    host: Optional[str] = event_field(default=None)
    port: Optional[int] = event_field(default=None)
    vhost: Optional[str] = event_field(default=None)


@dataclass
class AioPikaProducerEvent(MessagingProducerEvent, AioPikaEvent):
    event_name = AioPikaEvents.PRODUCE.value


@dataclass
class AioPikaConsumeEvent(MessagingConsumeEvent, AioPikaEvent):
    event_name = AioPikaEvents.CONSUME.value

    redelivered: Optional[bool] = event_field(default=None)
    message_headers: Optional[dict[str, Any]] = event_field(default=None)
    propagation_as_span_links: bool = event_field(default=False)
    start_ns: Optional[int] = event_field(default=None)
    previous_active_context: Any = event_field(default=None)

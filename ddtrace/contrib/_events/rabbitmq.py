from dataclasses import dataclass
from enum import Enum
from typing import Any
from typing import Optional

from ddtrace._trace.events import TracingEvent
from ddtrace.contrib._events.messaging import MessagingConsumeEvent
from ddtrace.contrib._events.messaging import MessagingProducerEvent
from ddtrace.internal.core.events import event_field


class RabbitMQEvents(str, Enum):
    PRODUCE = "rabbitmq.produce"
    CONSUME = "rabbitmq.consume"


@dataclass
class RabbitMQEvent(TracingEvent):
    """Raw RabbitMQ request data. Subscribers derive span tags and resource names from it."""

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
class RabbitMQProducerEvent(MessagingProducerEvent, RabbitMQEvent):
    event_name = RabbitMQEvents.PRODUCE.value


@dataclass
class RabbitMQConsumeEvent(MessagingConsumeEvent, RabbitMQEvent):
    event_name = RabbitMQEvents.CONSUME.value

    redelivered: Optional[bool] = event_field(default=None)
    message_headers: Optional[dict[str, Any]] = event_field(default=None)
    propagation_as_span_links: bool = event_field(default=False)
    start_ns: Optional[int] = event_field(default=None)

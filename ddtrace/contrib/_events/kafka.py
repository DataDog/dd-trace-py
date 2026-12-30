from dataclasses import dataclass
from typing import Any
from typing import Optional

from ddtrace._trace.events import TracingEvent
from ddtrace.contrib._events.messaging import MessagingConsumeEvent
from ddtrace.contrib._events.messaging import MessagingProducerEvent
from ddtrace.internal.core.events import event_field


@dataclass
class KafkaEvent(TracingEvent):
    """Raw Kafka request data. KafkaProduceSubscriber/KafkaConsumeSubscriber derive tags from it."""

    topic: Optional[str] = event_field(default=None)
    bootstrap_servers: Any = event_field(default=None)
    cluster_id: Optional[str] = event_field(default=None)
    message_key: Any = event_field(default=None)
    partition: Optional[int] = event_field(default=None)
    tombstone: Optional[bool] = event_field(default=None)
    message_offset: Optional[int] = event_field(default=None)


@dataclass
class KafkaProducerEvent(MessagingProducerEvent, KafkaEvent):
    event_name = "kafka.produce"

    overwrite_user_tags: bool = event_field(default=True)


@dataclass
class KafkaConsumeEvent(MessagingConsumeEvent, KafkaEvent):
    event_name = "kafka.consume"

    overwrite_user_tags: bool = event_field(default=True)

    group_id: Optional[str] = event_field(default=None)
    received_message: Optional[bool] = event_field(default=None)
    topics_partitions: Optional[dict[str, list[int]]] = event_field(default=None)
    error: Optional[BaseException] = event_field(default=None)

    message_headers: list[dict[str, Any]] = event_field(default_factory=list)
    propagation_as_span_links: bool = event_field(default=False)
    previous_active_context: Any = event_field(default=None)

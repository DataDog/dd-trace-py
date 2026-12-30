import pytest

from ddtrace import config
from ddtrace._trace.sampler import DatadogSampler
from ddtrace._trace.sampling_rule import SamplingRule
from ddtrace._trace.subscribers.kafka import KafkaConsumeSubscriber
from ddtrace._trace.subscribers.kafka import KafkaProduceSubscriber
from ddtrace._trace.subscribers.messaging import MessagingConsumeSubscriber
from ddtrace._trace.subscribers.messaging import MessagingProduceSubscriber
from ddtrace._trace.subscribers.rabbitmq import RabbitMQProduceSubscriber
from ddtrace.contrib._events.kafka import KafkaConsumeEvent
from ddtrace.contrib._events.kafka import KafkaProducerEvent
from ddtrace.contrib._events.messaging import MessagingConsumeEvent
from ddtrace.contrib._events.messaging import MessagingProducerEvent
from ddtrace.contrib._events.rabbitmq import RabbitMQProducerEvent
from ddtrace.internal import core
from ddtrace.internal.constants import MESSAGING_MESSAGE_ID
from ddtrace.internal.core import event_hub
from ddtrace.internal.settings.integration import IntegrationConfig
from ddtrace.internal.span_bus import span_from_context
from ddtrace.trace import tracer


@pytest.fixture(autouse=True)
def reset_event_hub():
    core._reset_context()
    event_hub.reset()
    # Header injection samples with this tracer.
    core.root.set_item("tracer", tracer)
    yield
    event_hub.reset()
    core._reset_context()
    # Tests that run later in this process need it too.
    core.root.set_item("tracer", tracer)


def _message_event(event_class, **kwargs):
    return event_class(
        component="test",
        integration_config=IntegrationConfig(config, "test", distributed_tracing_enabled=True),
        messaging_operation="message",
        destination="original",
        **kwargs,
    )


@pytest.mark.parametrize(
    "subscriber,event_class",
    ((MessagingProduceSubscriber, MessagingProducerEvent), (RabbitMQProduceSubscriber, RabbitMQProducerEvent)),
)
def test_sampling_sees_the_message_tags(test_spans, monkeypatch, subscriber, event_class):
    """Injecting the headers samples the trace, so the tags must be on the span before."""
    rules = [SamplingRule(0.0, tags={"messaging.destination.name": "original"}), SamplingRule(1.0)]
    monkeypatch.setattr(tracer, "_sampler", DatadogSampler(rules=rules))
    subscriber.register()
    with core.context_with_event(_message_event(event_class, distributed_headers={})) as ctx:
        assert span_from_context(ctx).context.sampling_priority == -1


@pytest.mark.parametrize("overwrite", (False, True))
@pytest.mark.parametrize(
    "subscriber,event_class",
    ((MessagingProduceSubscriber, MessagingProducerEvent), (MessagingConsumeSubscriber, MessagingConsumeEvent)),
)
def test_tags_changed_by_the_application(test_spans, subscriber, event_class, overwrite):
    subscriber.register()
    event = _message_event(event_class, tags={"actor.name": "original"}, overwrite_user_tags=overwrite)
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        span.set_tag("actor.name", "user")
        span.set_tag("messaging.destination.name", "user")
        event.message_id = "learned"
    expected = ("original", "original") if overwrite else ("user", "user")
    assert (span.get_tag("actor.name"), span.get_tag("messaging.destination.name")) == expected
    assert span.get_tag(MESSAGING_MESSAGE_ID) == "learned"


@pytest.mark.parametrize(
    "subscriber,event_class",
    ((KafkaProduceSubscriber, KafkaProducerEvent), (KafkaConsumeSubscriber, KafkaConsumeEvent)),
)
def test_kafka_overwrites_tags_changed_by_the_application(test_spans, subscriber, event_class):
    subscriber.register()
    event = _message_event(event_class, topic="topic", tags={"custom": "event"})
    changed = ("custom", "kafka.topic", "messaging.destination.name", "messaging.system")
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        for tag in changed:
            span.set_tag(tag, "user")
        span.set_tag("other", "user")
    assert [span.get_tag(tag) for tag in changed] == ["event", "topic", "topic", "kafka"]
    assert span.get_tag("other") == "user"

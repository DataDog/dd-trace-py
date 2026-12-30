import pytest

from ddtrace import config
from ddtrace._trace.function import FunctionInvocationEvent
from ddtrace._trace.sampler import DatadogSampler
from ddtrace._trace.sampling_rule import SamplingRule
from ddtrace._trace.subscribers.function import FunctionInvocationSubscriber
from ddtrace._trace.subscribers.kafka import KafkaConsumeSubscriber
from ddtrace._trace.subscribers.kafka import KafkaProduceSubscriber
from ddtrace._trace.subscribers.messaging import MessagingConsumeSubscriber
from ddtrace._trace.subscribers.messaging import MessagingProduceSubscriber
from ddtrace._trace.subscribers.rabbitmq import RabbitMQConsumeSubscriber
from ddtrace._trace.subscribers.rabbitmq import RabbitMQProduceSubscriber
from ddtrace.contrib._events.kafka import KafkaConsumeEvent
from ddtrace.contrib._events.kafka import KafkaProducerEvent
from ddtrace.contrib._events.messaging import MessagingConsumeEvent
from ddtrace.contrib._events.messaging import MessagingProducerEvent
from ddtrace.contrib._events.rabbitmq import RabbitMQConsumeEvent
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
    (
        (MessagingProduceSubscriber, MessagingProducerEvent),
        (MessagingConsumeSubscriber, MessagingConsumeEvent),
        (RabbitMQProduceSubscriber, RabbitMQProducerEvent),
        (RabbitMQConsumeSubscriber, RabbitMQConsumeEvent),
    ),
)
def test_sampling_sees_message_changes_of_products(test_spans, monkeypatch, subscriber, event_class):
    """A product changes the message when the span starts, before anything is sampled."""

    def change(ctx):
        ctx.event.destination = "changed"

    rules = [SamplingRule(0.0, tags={"messaging.destination.name": "original"}), SamplingRule(1.0)]
    monkeypatch.setattr(tracer, "_sampler", DatadogSampler(rules=rules))
    subscriber.register()
    core.on(f"span.starting.{event_class.event_name}", change)
    is_producer = issubclass(event_class, MessagingProducerEvent)
    event = _message_event(event_class, **({"distributed_headers": {}} if is_producer else {}))
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        assert span.get_tag("messaging.destination.name") == "changed"
        if is_producer:
            assert span.context.sampling_priority == 2
        if subscriber.__name__.startswith("RabbitMQ"):
            assert span.resource == "changed"


def test_parent_comes_from_the_message_headers_that_a_product_set(test_spans):
    def change(ctx):
        ctx.event.message_headers = [{"x-datadog-trace-id": "1234", "x-datadog-parent-id": "5678"}]

    KafkaConsumeSubscriber.register()
    core.on(f"span.starting.{KafkaConsumeEvent.event_name}", change)
    with core.context_with_event(_message_event(KafkaConsumeEvent, topic="topic")) as ctx:
        assert span_from_context(ctx).parent_id == 5678


def test_inject_headers_gets_only_propagation_headers(test_spans):
    """The headers of one message are not copied to the others of its batch."""
    first = {"message-id": "1"}
    second = {"message-id": "2"}
    MessagingProduceSubscriber.register()
    event = _message_event(MessagingProducerEvent, distributed_headers=first, inject_headers=second.update)
    with core.context_with_event(event) as ctx:
        parent_id = str(span_from_context(ctx).span_id)
    assert (first["message-id"], second["message-id"]) == ("1", "2")
    assert first["x-datadog-parent-id"] == second["x-datadog-parent-id"] == parent_id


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


def test_function_span_describes_the_trigger_that_a_product_set(test_spans):
    def change(ctx):
        ctx.event.function_name = "changed"

    FunctionInvocationSubscriber.register()
    core.on(f"span.starting.{FunctionInvocationEvent.event_name}", change)
    event = FunctionInvocationEvent(
        component="test",
        integration_config=IntegrationConfig(config, "test"),
        operation_name="function",
        trigger="Timer",
        function_name="original",
    )
    with core.context_with_event(event) as ctx:
        span = span_from_context(ctx)
        assert (span.resource, span.get_tag("aas.function.name")) == ("Timer changed", "changed")  # codespell:ignore

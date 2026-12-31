import contextlib
import importlib

import pika
import pytest

from ddtrace.internal import core
import ddtrace.internal.datastreams as datastreams
from ddtrace.internal.datastreams import data_streams_processor
from ddtrace.internal.datastreams.processor import PROPAGATION_KEY_BASE_64
from tests.contrib.pika.conftest import declare_queue
from tests.contrib.pika.test_pika import consume_one
from tests.utils import override_global_config


@pytest.fixture
def dsm_processor():
    with override_global_config(dict(_data_streams_enabled=True)):
        # Registers the DSM listeners; the integration stops dispatching to them once DSM is disabled again.
        import ddtrace.internal.datastreams.rabbitmq  # noqa: F401

        processor = data_streams_processor(reset=True)
        assert processor is not None
        try:
            yield processor
        finally:
            # Clear the buckets so shutdown does not wait on flushing them.
            processor._buckets.clear()
            processor.shutdown(timeout=5)
            datastreams._processor = None


@contextlib.contextmanager
def receive_events():
    events = []

    def record(queue, headers, body, ctx):
        events.append(queue)

    core.on("rabbitmq.receive.post", record)
    try:
        yield events
    finally:
        core.reset_listeners("rabbitmq.receive.post", record)


def checkpoints(processor):
    """Return (edge_tags, hash, parent_hash) for every checkpoint recorded so far."""
    return [key for bucket in processor._buckets.values() for key in bucket.pathway_stats]


def checkpoint(processor, direction):
    matches = [key for key in checkpoints(processor) if f"direction:{direction}" in key[0]]
    assert len(matches) == 1, checkpoints(processor)
    return matches[0]


def bound_queue(channel, routing_key):
    exchange = "dsm-orders"
    channel.exchange_declare(exchange, exchange_type="topic", auto_delete=True)
    queue = declare_queue(channel)
    channel.queue_bind(queue, exchange, routing_key=routing_key)
    return exchange, queue


def test_named_exchange_checkpoints_link_through_headers(connection, channel, dsm_processor, test_spans):
    exchange, queue = bound_queue(channel, "order.created")
    headers = {"application": "preserved"}

    channel.basic_publish(exchange, "order.created", b"payload", pika.BasicProperties(headers=headers))
    _method, properties, _body = channel.basic_get(queue, auto_ack=True)

    produce = checkpoint(dsm_processor, "out")
    consume = checkpoint(dsm_processor, "in")
    assert produce[0] == "direction:out,exchange:dsm-orders,has_routing_key:true,type:rabbitmq"
    assert consume[0] == f"direction:in,topic:{queue},type:rabbitmq"
    assert consume[2] == produce[1]
    # DSM propagates with trace propagation off, through a copy of the caller's properties.
    assert PROPAGATION_KEY_BASE_64 in properties.headers
    assert "x-datadog-trace-id" not in properties.headers
    assert headers == {"application": "preserved"}
    publish = next(span for span in test_spans.spans if span.name == "rabbitmq.publish")
    receive = next(span for span in test_spans.spans if span.name == "rabbitmq.get")
    assert publish.get_tag("pathway.hash") == str(produce[1])
    assert receive.get_tag("pathway.hash") == str(consume[1])


def test_default_exchange_uses_queue_as_topic(connection, channel, dsm_processor):
    queue = declare_queue(channel)

    channel.basic_publish("", queue, b"payload")
    channel.basic_get(queue, auto_ack=True)

    produce = checkpoint(dsm_processor, "out")
    consume = checkpoint(dsm_processor, "in")
    # Both sides name the queue, as kombu does, so default-exchange producers link to their consumers.
    assert produce[0] == f"direction:out,topic:{queue},type:rabbitmq"
    assert consume[0] == f"direction:in,topic:{queue},type:rabbitmq"
    assert consume[2] == produce[1]


def test_callback_consume_is_tagged_with_queue_name(connection, channel, dsm_processor):
    exchange, queue = bound_queue(channel, "order.*")

    channel.basic_publish(exchange, "order.created", b"payload")
    consume_one(connection, channel, queue)

    produce = checkpoint(dsm_processor, "out")
    consume = checkpoint(dsm_processor, "in")
    # The topic is the queue, not the routing key the message was published with.
    assert consume[0] == f"direction:in,topic:{queue},type:rabbitmq"
    assert consume[2] == produce[1]


def test_empty_get_and_idle_consume_are_not_receives(connection, channel, dsm_processor):
    queue = declare_queue(channel)

    with receive_events() as events:
        assert channel.basic_get(queue) == (None, None, None)
        assert next(channel.consume(queue, inactivity_timeout=0.1)) == (None, None, None)
        channel.cancel()

    assert events == []
    assert not [key for key in checkpoints(dsm_processor) if "direction:in" in key[0]]


def test_each_pulled_message_is_checkpointed_once(connection, channel, dsm_processor):
    queue = declare_queue(channel)
    bodies = []

    # Publish right before each step, so a push consumer cannot take the next step's message.
    with receive_events() as events:
        channel.basic_publish("", queue, b"get")
        bodies.append(channel.basic_get(queue, auto_ack=True)[2])
        channel.basic_publish("", queue, b"consume")
        bodies.extend(consume_one(connection, channel, queue))
        channel.basic_publish("", queue, b"generator")
        for _method, _properties, body in channel.consume(queue, auto_ack=True, inactivity_timeout=2):
            bodies.append(body)
            break
        channel.cancel()

    assert bodies == [b"get", b"consume", b"generator"]
    assert events == [queue, queue, queue]


def test_empty_queue_name_on_named_exchange_records_no_checkpoint(connection, channel, dsm_processor):
    exchange, _queue = bound_queue(channel, "order.*")
    channel.basic_publish(exchange, "order.created", b"payload")

    with receive_events() as events:
        # RabbitMQ resolves an empty name to the last queue declared on the channel; the routing key does not name it.
        method, _properties, _body = channel.basic_get("", auto_ack=True)

    assert method is not None
    assert events == []
    assert not [key for key in checkpoints(dsm_processor) if "direction:in" in key[0]]


def test_disabled_dsm_adds_no_header(connection, channel, test_spans):
    queue = declare_queue(channel)

    with receive_events() as events:
        channel.basic_publish("", queue, b"payload")
        _method, properties, _body = channel.basic_get(queue, auto_ack=True)

    assert PROPAGATION_KEY_BASE_64 not in (properties.headers or {})
    assert events == []
    assert all(span.get_tag("pathway.hash") is None for span in test_spans.spans)


def test_dsm_listeners_register_when_imported_with_dsm_disabled(connection, channel):
    import ddtrace.internal.datastreams.rabbitmq as dsm_rabbitmq

    core.reset_listeners("rabbitmq.publish.start", dsm_rabbitmq.handle_rabbitmq_publish)
    core.reset_listeners("rabbitmq.receive.post", dsm_rabbitmq.handle_rabbitmq_receive)
    with override_global_config(dict(_data_streams_enabled=False)):
        importlib.reload(dsm_rabbitmq)

    with override_global_config(dict(_data_streams_enabled=True)):
        processor = data_streams_processor(reset=True)
        assert processor is not None
        try:
            queue = declare_queue(channel)
            channel.basic_publish("", queue, b"payload")
            channel.basic_get(queue, auto_ack=True)

            produce = checkpoint(processor, "out")
            consume = checkpoint(processor, "in")
            assert consume[2] == produce[1]
        finally:
            processor._buckets.clear()
            processor.shutdown(timeout=5)
            datastreams._processor = None

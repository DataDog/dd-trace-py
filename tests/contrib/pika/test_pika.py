import threading
import time
from unittest import mock

import pika
import pytest

from ddtrace.contrib.internal.pika.patch import PIKA_VERSION
from ddtrace.contrib.internal.pika.patch import unpatch
from ddtrace.internal import core
from ddtrace.internal.constants import _PROPAGATION_BEHAVIOR_RESTART
from ddtrace.internal.settings._config import config
from ddtrace.trace import tracer
from tests.contrib.pika.conftest import CONNECTION_PARAMETERS
from tests.contrib.pika.conftest import connect_blocking
from tests.contrib.pika.conftest import declare_queue
from tests.utils import override_config
from tests.utils import override_global_config


def wait_for(connection, predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting for RabbitMQ"
        connection.process_data_events(time_limit=0.1)


def spans_named(test_spans, name):
    return [span for span in test_spans.spans if span.name == name]


def only_span(test_spans, name):
    spans = spans_named(test_spans, name)
    assert len(spans) == 1, [span.name for span in test_spans.spans]
    return spans[0]


def consume_one(connection, channel, queue, callback=None):
    """Register a BlockingChannel consumer, dispatch one message to it, then cancel it."""
    received = []

    def on_message(ch, method, properties, body):
        received.append(body)
        if callback is not None:
            callback(ch, method, properties, body)

    consumer_tag = channel.basic_consume(queue, on_message, auto_ack=True)
    try:
        wait_for(connection, lambda: received)
    finally:
        channel.basic_cancel(consumer_tag)
    return received


def _run_blocking_flow(queue_name):
    connection = connect_blocking()
    try:
        channel = connection.channel()
        queue = declare_queue(channel, queue_name)
        channel.basic_publish("", queue, b"get", pika.BasicProperties(message_id="get-message"))
        method, _properties, _body = channel.basic_get(queue, auto_ack=True)
        assert method is not None
        channel.basic_publish("", queue, b"consume", pika.BasicProperties(message_id="consume-message"))
        consume_one(connection, channel, queue)
        channel.queue_delete(queue)
    finally:
        if connection.is_open:
            connection.close()


@pytest.mark.snapshot(ignores=["meta.tracestate"])
def test_blocking_publish_get_and_consume(pika_distributed_tracing):
    _run_blocking_flow("ddtrace-pika-snapshot")


@pytest.mark.snapshot(ignores=["meta.tracestate"])
@pytest.mark.subprocess(
    env={
        "DD_PIKA_SERVICE": "pika-service",
        "DD_SERVICE": "application-service",
        "DD_PIKA_DISTRIBUTED_TRACING": "true",
        "DD_TRACE_SPAN_ATTRIBUTE_SCHEMA": "v0",
    },
    ddtrace_run=True,
    err=None,
)
def test_schema_v0_and_service_override():
    from tests.contrib.pika.test_pika import _run_blocking_flow

    _run_blocking_flow("ddtrace-pika-schema-snapshot")


@pytest.mark.snapshot(ignores=["meta.tracestate"])
@pytest.mark.subprocess(
    env={
        "DD_PIKA_SERVICE_NAME": "pika-service-alias",
        "DD_SERVICE": "application-service",
        "DD_PIKA_DISTRIBUTED_TRACING": "true",
        "DD_TRACE_SPAN_ATTRIBUTE_SCHEMA": "v1",
    },
    ddtrace_run=True,
    err=None,
)
def test_schema_v1_and_service_name_alias():
    from tests.contrib.pika.test_pika import _run_blocking_flow

    _run_blocking_flow("ddtrace-pika-schema-snapshot")


@pytest.mark.subprocess(
    env={"DD_PIKA_DISTRIBUTED_TRACING": "true", "DD_TRACE_SPAN_ATTRIBUTE_SCHEMA": "v1"},
    ddtrace_run=True,
    err=None,
)
def test_schema_v1_operation_names():
    from ddtrace.trace import tracer
    from tests.contrib.pika.test_pika import _run_blocking_flow
    from tests.utils import DummyWriter

    writer = DummyWriter()
    tracer._span_aggregator.writer = writer
    _run_blocking_flow("ddtrace-pika-schema-v1-names")
    names = sorted(span.name for span in writer.pop())
    assert names == ["rabbitmq.process", "rabbitmq.receive", "rabbitmq.send", "rabbitmq.send"], names


def test_default_publish_does_not_propagate(connection, channel, test_spans):
    queue = declare_queue(channel)
    channel.basic_publish("", queue, b"payload")
    _method, properties, _body = channel.basic_get(queue, auto_ack=True)

    assert "x-datadog-trace-id" not in (properties.headers or {})
    assert "traceparent" not in (properties.headers or {})
    publish = only_span(test_spans, "rabbitmq.publish")
    receive = only_span(test_spans, "rabbitmq.get")
    assert receive.trace_id != publish.trace_id
    assert receive.parent_id is None


def test_publish_copies_properties_and_redacts_body(connection, channel, pika_distributed_tracing, test_spans):
    queue = declare_queue(channel)
    headers = {"application": "preserved"}
    properties = pika.BasicProperties(headers=headers, message_id="message-1")

    channel.basic_publish("", queue, b"payload", properties)
    method, received, _body = channel.basic_get(queue)
    channel.basic_ack(method.delivery_tag)

    # The caller's properties and headers dict are left untouched; the broker sees the injected copy.
    assert properties.headers is headers
    assert headers == {"application": "preserved"}
    assert received.headers["application"] == "preserved"
    assert "x-datadog-trace-id" in received.headers
    publish = only_span(test_spans, "rabbitmq.publish")
    receive = only_span(test_spans, "rabbitmq.get")
    assert not [span for span in test_spans.spans if span.name in {"rabbitmq.ack", "rabbitmq.nack", "rabbitmq.reject"}]
    assert receive.trace_id == publish.trace_id
    assert receive.parent_id == publish.span_id
    assert receive.get_tag("rabbitmq.queue") == queue
    assert receive.get_tag("messaging.message_id") == "message-1"
    assert receive.get_tag("rabbitmq.redelivered") == "false"
    assert receive.get_metric("network.destination.port") == CONNECTION_PARAMETERS.port
    assert receive.get_tag("network.destination.port") is None
    assert receive.get_tag("out.vhost") == "/"
    assert f"p:{publish.span_id:016x}" in received.headers["tracestate"]
    tags = repr([span.get_tags() for span in test_spans.spans])
    assert "payload" not in tags
    assert "preserved" not in tags


def test_publish_without_properties_injects_headers(connection, channel, pika_distributed_tracing):
    queue = declare_queue(channel)
    channel.basic_publish(exchange="", routing_key=queue, body=b"payload")
    _method, properties, _body = channel.basic_get(queue, auto_ack=True)

    assert "x-datadog-trace-id" in properties.headers


def test_blocking_publish_is_traced_once(connection, channel, test_spans):
    queue = declare_queue(channel)
    channel.basic_publish("", queue, b"payload")

    publish = only_span(test_spans, "rabbitmq.publish")
    assert publish.get_tag("rabbitmq.routing_key") == queue
    assert publish.get_tag("component") == "pika"


def test_publisher_confirm_failure_emits_error_span(connection, channel, test_spans):
    channel.confirm_delivery()

    with pytest.raises(pika.exceptions.UnroutableError):
        channel.basic_publish("", "ddtrace-pika-no-such-queue", b"payload", mandatory=True)

    publish = only_span(test_spans, "rabbitmq.publish")
    assert publish.error == 1
    assert publish.get_tag("error.type") == "pika.exceptions.UnroutableError"


def test_blocking_consumer_callback_runs_in_process_span(connection, channel, pika_distributed_tracing, test_spans):
    queue = declare_queue(channel, "ddtrace-pika-callback")
    active = []

    try:
        channel.basic_publish("", queue, b"payload")
        consume_one(connection, channel, queue, lambda *args: active.append(tracer.current_span().name))
    finally:
        channel.queue_delete(queue)

    publish = only_span(test_spans, "rabbitmq.publish")
    process = only_span(test_spans, "rabbitmq.consume")
    assert active == ["rabbitmq.consume"]
    assert process.parent_id == publish.span_id
    assert process.resource == queue
    assert process.get_tag("rabbitmq.queue") == queue
    assert process.get_tag("messaging.operation") == "process"


def test_callable_object_callback(connection, channel, test_spans):
    queue = declare_queue(channel)
    received = []

    class Handler:
        def __call__(self, ch, method, properties, body):
            received.append(body)

    channel.basic_publish("", queue, b"payload")
    consumer_tag = channel.basic_consume(queue, Handler(), auto_ack=True)
    wait_for(connection, lambda: received)
    channel.basic_cancel(consumer_tag)

    assert received == [b"payload"]
    assert only_span(test_spans, "rabbitmq.consume").get_tag("rabbitmq.queue") == queue


def test_callback_error_emits_error_span(connection, channel, test_spans):
    queue = declare_queue(channel)

    def fail(ch, method, properties, body):
        raise ValueError("handler failed")

    channel.basic_publish("", queue, b"payload")
    channel.basic_consume(queue, fail, auto_ack=True)
    with pytest.raises(ValueError):
        wait_for(connection, lambda: False)

    process = only_span(test_spans, "rabbitmq.consume")
    assert process.error == 1
    assert process.get_tag("error.type") == "builtins.ValueError"


def test_empty_basic_get_emits_no_span(connection, channel, test_spans):
    queue = declare_queue(channel)

    assert channel.basic_get(queue) == (None, None, None)
    assert not [span for span in test_spans.spans if span.name.startswith("rabbitmq.")]


def test_basic_get_error_emits_error_span(connection, channel, test_spans):
    queue = declare_queue(channel)
    # Closing the connection closes the channel client-side, so no frame reaches the broker (pika 1.0 sends one
    # for a basic_get on a channel closed by itself, and the broker then closes the connection).
    connection.close()

    with pytest.raises((pika.exceptions.ChannelWrongStateError, pika.exceptions.ConnectionWrongStateError)):
        channel.basic_get(queue)

    receive = only_span(test_spans, "rabbitmq.get")
    assert receive.error == 1
    assert receive.get_tag("rabbitmq.queue") == queue


def test_consume_generator_emits_receive_span_per_message(connection, channel, pika_distributed_tracing, test_spans):
    queue = declare_queue(channel)
    for body in (b"first", b"second"):
        channel.basic_publish("", queue, body)
    publishes = spans_named(test_spans, "rabbitmq.publish")

    bodies = []
    active_in_loop = []
    with tracer.trace("worker") as worker:
        for method, _properties, body in channel.consume(queue, auto_ack=True, inactivity_timeout=2):
            bodies.append(body)
            active_in_loop.append(tracer.current_span())
            if len(bodies) == 2:
                break
    channel.cancel()

    receives = spans_named(test_spans, "rabbitmq.get")
    assert bodies == [b"first", b"second"]
    # The receive span is finished before the item is yielded, so it is never the active span in the loop body.
    assert active_in_loop == [worker, worker]
    assert [span.parent_id for span in receives] == [publish.span_id for publish in publishes]
    assert all(span.get_tag("messaging.operation") == "receive" for span in receives)
    assert all(span.get_tag("rabbitmq.queue") == queue for span in receives)


def test_consume_generator_error_emits_error_span(connection, channel, test_spans):
    queue = declare_queue(channel)
    generator = channel.consume(queue, inactivity_timeout=2)
    # With the connection closed, the generator raises on its first wait without sending anything to the broker.
    connection.close()

    with pytest.raises((pika.exceptions.ChannelWrongStateError, pika.exceptions.ConnectionWrongStateError)):
        next(generator)

    receive = only_span(test_spans, "rabbitmq.get")
    assert receive.error == 1
    assert receive.get_tag("rabbitmq.queue") == queue


def test_consume_inactivity_timeout_emits_no_span(connection, channel, test_spans):
    queue = declare_queue(channel)

    for item in channel.consume(queue, inactivity_timeout=0.1):
        assert item == (None, None, None)
        break
    channel.cancel()

    assert not [span for span in test_spans.spans if span.name.startswith("rabbitmq.")]


def test_consume_generator_close_closes_pika_generator(connection, channel, test_spans):
    queue = declare_queue(channel)
    channel.basic_publish("", queue, b"payload")

    generator = channel.consume(queue, auto_ack=True, inactivity_timeout=2)
    assert next(generator)[2] == b"payload"
    inner = generator.gi_frame.f_locals["consumer"]
    generator.close()
    channel.cancel()

    assert inner.gi_frame is None
    assert len(spans_named(test_spans, "rabbitmq.get")) == 1


def test_select_connection_get_and_consume(pika_distributed_tracing, test_spans):
    state = {}

    def on_open(conn):
        conn.channel(on_open_callback=on_channel_open)

    def on_channel_open(ch):
        ch.queue_declare("", exclusive=True, auto_delete=True, callback=lambda frame: on_queue(ch, frame.method.queue))

    def on_queue(ch, queue):
        state["queue"] = queue
        ch.basic_publish("", queue, b"get")
        ch.basic_get(queue, on_get, auto_ack=True)

    def on_get(ch, method, properties, body):
        state["get_active"] = tracer.current_span().name
        ch.basic_consume(state["queue"], on_message, auto_ack=True)
        ch.basic_publish("", state["queue"], b"consume")

    def on_message(ch, method, properties, body):
        state["consume_active"] = tracer.current_span().name
        ch.connection.close()

    def stop(*args):
        conn.ioloop.stop()

    conn = pika.SelectConnection(
        CONNECTION_PARAMETERS, on_open_callback=on_open, on_open_error_callback=stop, on_close_callback=stop
    )
    conn.ioloop.call_later(10, stop)
    conn.ioloop.start()

    assert state.get("consume_active") == "rabbitmq.consume", state
    assert state["get_active"] == "rabbitmq.get"
    first_publish, second_publish = spans_named(test_spans, "rabbitmq.publish")
    receive = only_span(test_spans, "rabbitmq.get")
    process = only_span(test_spans, "rabbitmq.consume")
    assert receive.parent_id == first_publish.span_id
    # The basic_get callback runs inside the receive span, so its publish is a child of it.
    assert second_publish.parent_id == receive.span_id
    assert process.parent_id == second_publish.span_id
    assert process.get_tag("rabbitmq.queue") == state["queue"]


def test_pika_internal_consumer_callback_gets_receive_span(pika_distributed_tracing, test_spans):
    """Adapters like TwistedChannel register a pika-defined closure that only queues the message for the application."""
    state = {}

    def on_open(conn):
        conn.channel(on_open_callback=on_channel_open)

    def on_channel_open(ch):
        ch.queue_declare("", exclusive=True, callback=lambda frame: on_queue(ch, frame.method.queue))

    def on_queue(ch, queue):
        state["queue"] = queue
        ch.basic_consume(queue, hand_off, auto_ack=True)
        ch.basic_publish("", queue, b"payload")

    def hand_off(ch, method, properties, body):
        state["active"] = tracer.current_span()
        ch.connection.close()

    hand_off.__module__ = "pika.adapters.twisted_connection"

    def stop(*args):
        conn.ioloop.stop()

    conn = pika.SelectConnection(
        CONNECTION_PARAMETERS, on_open_callback=on_open, on_open_error_callback=stop, on_close_callback=stop
    )
    conn.ioloop.call_later(10, stop)
    conn.ioloop.start()

    assert "active" in state, state
    assert state["active"] is None
    assert not spans_named(test_spans, "rabbitmq.consume")
    publish = only_span(test_spans, "rabbitmq.publish")
    receive = only_span(test_spans, "rabbitmq.get")
    assert receive.parent_id == publish.span_id
    assert receive.get_tag("rabbitmq.queue") == state["queue"]


@pytest.mark.skipif(PIKA_VERSION < (1, 5, 0), reason="pika.Connection (thread-safe adapter) was added in pika 1.5.0")
def test_thread_safe_connection_publish_get_and_consume(pika_distributed_tracing, test_spans):
    connection = pika.Connection(CONNECTION_PARAMETERS)
    try:
        channel = connection.channel()
        queue = channel.queue_declare("", exclusive=True).method.queue
        headers = {"application": "preserved"}
        properties = pika.BasicProperties(headers=headers, message_id="thread-safe-message")

        assert channel.basic_get(queue, auto_ack=True) == (None, None, None)
        channel.basic_publish("", queue, b"get", properties)
        _method, received, _body = channel.basic_get(queue, auto_ack=True)

        processed = threading.Event()
        active = []

        def on_message(ch, method, props, body):
            active.append(tracer.current_span().name)
            processed.set()

        consumer_tag = channel.basic_consume(queue, on_message, auto_ack=True)
        channel.basic_publish("", queue, b"consume")
        assert processed.wait(timeout=5)
        channel.basic_cancel(consumer_tag)
    finally:
        connection.close()

    # The caller's properties are untouched; the broker sees the injected copy.
    assert headers == {"application": "preserved"}
    assert received.headers["application"] == "preserved"
    assert "x-datadog-trace-id" in received.headers
    assert active == ["rabbitmq.consume"]
    # Two publishes, one receive and one processing span: pika's internal closures add none.
    assert len(test_spans.spans) == 4, [span.name for span in test_spans.spans]
    first_publish, second_publish = spans_named(test_spans, "rabbitmq.publish")
    receive = only_span(test_spans, "rabbitmq.get")
    process = only_span(test_spans, "rabbitmq.consume")
    assert receive.parent_id == first_publish.span_id
    assert receive.get_tag("messaging.message_id") == "thread-safe-message"
    assert process.parent_id == second_publish.span_id
    assert process.get_tag("rabbitmq.queue") == queue
    assert process.get_metric("network.destination.port") == CONNECTION_PARAMETERS.port


def test_registered_callback_stops_tracing_after_unpatch(connection, channel, pika_distributed_tracing, test_spans):
    queue = declare_queue(channel)
    dsm_events = []

    def record_receive(queue_name, headers, body, ctx):
        dsm_events.append(queue_name)

    received = []
    core.on("rabbitmq.receive.post", record_receive)
    try:
        consumer_tag = channel.basic_consume(queue, lambda ch, m, p, body: received.append(body), auto_ack=True)
        generator_queue = declare_queue(channel)
        generator = channel.consume(generator_queue, auto_ack=True, inactivity_timeout=2)
        unpatch()
        with override_global_config({"_data_streams_enabled": True}):
            channel.basic_publish("", queue, b"after-unpatch")
            wait_for(connection, lambda: received)
            channel.basic_publish("", generator_queue, b"generator-after-unpatch")
            generator_body = next(generator)[2]
        channel.basic_cancel(consumer_tag)
        generator.close()
        channel.cancel()
    finally:
        core.reset_listeners("rabbitmq.receive.post", record_receive)

    assert received == [b"after-unpatch"]
    assert generator_body == b"generator-after-unpatch"
    assert dsm_events == []
    assert not [span for span in test_spans.spans if span.name.startswith("rabbitmq.")]


def test_span_link_mode_survives_consumer_header_mutation(connection, channel, pika_distributed_tracing, test_spans):
    queue = declare_queue(channel)
    channel.basic_publish("", queue, b"payload")
    publish = only_span(test_spans, "rabbitmq.publish")

    with override_config("pika", {"propagation_as_span_links": True}):
        consume_one(connection, channel, queue, lambda ch, method, properties, body: properties.headers.clear())

    process = only_span(test_spans, "rabbitmq.consume")
    assert process.trace_id != publish.trace_id
    assert [(link.trace_id, link.span_id) for link in process._get_links()] == [(publish.trace_id, publish.span_id)]


def test_consumer_side_propagation_can_be_disabled(connection, channel, pika_distributed_tracing, test_spans):
    queue = declare_queue(channel)
    channel.basic_publish("", queue, b"payload")
    publish = only_span(test_spans, "rabbitmq.publish")

    with override_config("pika", {"distributed_tracing_enabled": False}):
        _method, properties, _body = channel.basic_get(queue, auto_ack=True)

    assert "x-datadog-trace-id" in properties.headers
    assert only_span(test_spans, "rabbitmq.get").trace_id != publish.trace_id


def test_restart_extraction_starts_linked_trace_with_baggage(connection, channel, pika_distributed_tracing, test_spans):
    queue = declare_queue(channel)
    with tracer.trace("producer") as producer:
        producer.context.set_baggage_item("tenant", "acme")
        channel.basic_publish("", queue, b"get")
        channel.basic_publish("", queue, b"consume")
    first_publish, second_publish = spans_named(test_spans, "rabbitmq.publish")

    with mock.patch.object(config, "_propagation_behavior_extract", _PROPAGATION_BEHAVIOR_RESTART):
        channel.basic_get(queue, auto_ack=True)
        consume_one(connection, channel, queue)

    for name, publish in (("rabbitmq.get", first_publish), ("rabbitmq.consume", second_publish)):
        span = only_span(test_spans, name)
        assert span.trace_id != publish.trace_id, name
        assert [(link.trace_id, link.span_id) for link in span._get_links()] == [(publish.trace_id, publish.span_id)], (
            name
        )
        assert span.context.get_baggage_item("tenant") == "acme", name


def test_baggage_only_message_preserves_active_local_parent(connection, channel, test_spans):
    queue = declare_queue(channel)
    channel.basic_publish("", queue, b"get", pika.BasicProperties(headers={"baggage": "tenant=acme"}))
    channel.basic_publish("", queue, b"consume", pika.BasicProperties(headers={"baggage": "tenant=acme"}))

    with override_config("pika", {"distributed_tracing_enabled": True}):
        with tracer.trace("local") as local:
            channel.basic_get(queue, auto_ack=True)
            consume_one(connection, channel, queue)

    assert only_span(test_spans, "rabbitmq.get").parent_id == local.span_id
    assert only_span(test_spans, "rabbitmq.consume").parent_id == local.span_id


def test_root_publish_sampling_rule_sees_resource_and_tags(connection, channel, pika_distributed_tracing, test_spans):
    from ddtrace._trace.sampler import DatadogSampler
    from ddtrace._trace.sampling_rule import SamplingRule
    from ddtrace.constants import USER_REJECT

    exchange = "ddtrace-pika-sampling-test"
    channel.exchange_declare(exchange, exchange_type="direct", auto_delete=True)
    queue = declare_queue(channel)
    channel.queue_bind(queue, exchange, routing_key="orders")

    previous_sampler = tracer._sampler
    tracer._sampler = DatadogSampler(
        rules=[
            SamplingRule(sample_rate=0.0, resource=exchange, tags={"rabbitmq.exchange": exchange}),
            SamplingRule(sample_rate=1.0),
        ]
    )
    try:
        channel.basic_publish(exchange, "orders", b"payload")
        _method, properties, _body = channel.basic_get(queue, auto_ack=True)
    finally:
        tracer._sampler = previous_sampler

    publish = only_span(test_spans, "rabbitmq.publish")
    assert publish.context.sampling_priority == USER_REJECT
    assert properties.headers["x-datadog-sampling-priority"] == str(USER_REJECT)

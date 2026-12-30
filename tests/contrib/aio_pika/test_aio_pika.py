import asyncio
import contextlib
from unittest import mock
import warnings

import aio_pika
import aiormq
import pytest

from ddtrace.contrib.internal.aio_pika.patch import _PROCESSING_MESSAGE
from ddtrace.contrib.internal.aio_pika.patch import unpatch
from ddtrace.internal import core
from ddtrace.internal.constants import _PROPAGATION_BEHAVIOR_RESTART
from ddtrace.internal.settings._config import config
from ddtrace.trace import tracer
from tests.contrib.aio_pika.conftest import AMQP_URL
from tests.contrib.config import RABBITMQ_CONFIG
from tests.utils import override_config
from tests.utils import override_global_config


async def _run_pull_flow(queue_name):
    connection = await aio_pika.connect(AMQP_URL)
    try:
        channel = await connection.channel()
        queue = await channel.declare_queue(queue_name, durable=True)
        message = aio_pika.Message(b"payload", message_id="snapshot-message")
        try:
            confirmation = await channel.default_exchange.publish(message, routing_key=queue.name)
            incoming = await queue.get(timeout=2)
            assert incoming is not None
            async with incoming.process():
                pass
            assert confirmation is not None
        finally:
            await queue.delete(if_unused=False, if_empty=False)
    finally:
        await connection.close()


@pytest.mark.asyncio
@pytest.mark.snapshot(ignores=["meta.tracestate"])
async def test_publish_get_and_process(rabbitmq_connection, aio_pika_distributed_tracing):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue("ddtrace-aio-pika-snapshot", durable=True)
    message = aio_pika.Message(
        b"payload",
        headers={"application": "preserved"},
        message_id="snapshot-message",
    )

    try:
        confirmation = await channel.default_exchange.publish(message, routing_key=queue.name)
        incoming = await queue.get(timeout=2)
        assert incoming is not None
        async with incoming.process():
            pass

        assert confirmation is not None
        assert message.headers == {"application": "preserved"}
        assert "x-datadog-trace-id" in incoming.headers
        assert "tracestate" in incoming.headers
    finally:
        await queue.delete(if_unused=False, if_empty=False)


@pytest.mark.asyncio
@pytest.mark.snapshot(ignores=["meta.tracestate"])
async def test_publish_callback_and_process(rabbitmq_connection, aio_pika_distributed_tracing):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue("ddtrace-aio-pika-callback-snapshot", durable=True)
    processed = asyncio.Event()

    async def callback(message):
        async with message.process():
            pass
        processed.set()

    try:
        consumer_tag = await queue.consume(callback)
        await channel.default_exchange.publish(
            aio_pika.Message(b"payload", message_id="callback-snapshot-message"),
            routing_key=queue.name,
        )
        await asyncio.wait_for(processed.wait(), timeout=2)
        await queue.cancel(consumer_tag)
        await asyncio.sleep(0)
    finally:
        await queue.delete(if_unused=False, if_empty=False)


@pytest.mark.snapshot(ignores=["meta.tracestate"])
@pytest.mark.subprocess(
    env={
        "DD_AIO_PIKA_SERVICE": "aio-pika-service",
        "DD_SERVICE": "application-service",
        "DD_AIO_PIKA_DISTRIBUTED_TRACING": "true",
        "DD_TRACE_SPAN_ATTRIBUTE_SCHEMA": "v0",
    },
    ddtrace_run=True,
    err=None,
)
def test_schema_v0_and_service_override():
    import asyncio

    from tests.contrib.aio_pika.test_aio_pika import _run_pull_flow

    asyncio.run(_run_pull_flow("ddtrace-aio-pika-schema-snapshot"))


@pytest.mark.snapshot(ignores=["meta.tracestate"])
@pytest.mark.subprocess(
    env={
        "DD_AIO_PIKA_SERVICE_NAME": "aio-pika-service-alias",
        "DD_SERVICE": "application-service",
        "DD_AIO_PIKA_DISTRIBUTED_TRACING": "true",
        "DD_TRACE_SPAN_ATTRIBUTE_SCHEMA": "v1",
    },
    ddtrace_run=True,
    err=None,
)
def test_schema_v1_and_service_name_alias():
    import asyncio

    from tests.contrib.aio_pika.test_aio_pika import _run_pull_flow

    asyncio.run(_run_pull_flow("ddtrace-aio-pika-schema-snapshot"))


@pytest.mark.subprocess(
    env={
        "DD_AIO_PIKA_DISTRIBUTED_TRACING": "true",
        "DD_TRACE_SPAN_ATTRIBUTE_SCHEMA": "v1",
    },
    ddtrace_run=True,
    err=None,
)
def test_schema_v1_operation_names():
    import asyncio

    from ddtrace.trace import tracer
    from tests.contrib.aio_pika.test_aio_pika import _run_pull_flow
    from tests.utils import DummyWriter

    writer = DummyWriter()
    tracer._span_aggregator.writer = writer
    asyncio.run(_run_pull_flow("ddtrace-aio-pika-schema-v1-names"))
    names = {span.name for span in writer.pop()}
    assert names == {"rabbitmq.send", "rabbitmq.receive", "rabbitmq.process"}


@pytest.mark.asyncio
async def test_default_publish_does_not_propagate(rabbitmq_connection, test_spans):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)

    await channel.default_exchange.publish(aio_pika.Message(b"payload"), routing_key=queue.name)
    incoming = await queue.get(timeout=2)
    async with incoming.process():
        pass

    assert "x-datadog-trace-id" not in (incoming.headers or {})
    assert "traceparent" not in (incoming.headers or {})
    spans = {span.name: span for span in test_spans.spans}
    assert spans["rabbitmq.consume"].trace_id != spans["rabbitmq.publish"].trace_id
    assert spans["rabbitmq.get"].parent_id is None


@pytest.mark.asyncio
async def test_publish_get_redacts_body_and_sets_int_port(
    rabbitmq_connection, aio_pika_distributed_tracing, test_spans
):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    message = aio_pika.Message(b"payload", headers={"application": "preserved"}, message_id="message-1")

    confirmation = await channel.default_exchange.publish(message, routing_key=queue.name)
    incoming = await queue.get(timeout=2)
    await incoming.ack(multiple=False)

    assert confirmation is not None
    assert message.headers == {"application": "preserved"}
    assert incoming.headers["application"] == "preserved"
    assert "x-datadog-trace-id" in incoming.headers
    publish = next(span for span in test_spans.spans if span.name == "rabbitmq.publish")
    receive = next(span for span in test_spans.spans if span.name == "rabbitmq.get")
    assert not [span for span in test_spans.spans if span.name in {"rabbitmq.ack", "rabbitmq.nack", "rabbitmq.reject"}]
    assert receive.trace_id == publish.trace_id
    assert receive.parent_id == publish.span_id
    assert receive.get_tag("rabbitmq.queue") == queue.name
    assert receive.get_metric("network.destination.port") == 5672
    assert receive.get_tag("network.destination.port") is None
    assert f"p:{publish.span_id:016x}" in incoming.headers["tracestate"]
    assert receive.context._tracestate.startswith("dd=s:1;t.dm:-0;t.tid:")
    tags = repr([span.get_tags() for span in test_spans.spans])
    assert "payload" not in tags
    assert "preserved" not in tags
    assert "consumer_tag" not in tags
    assert "delivery_tag" not in tags


@pytest.mark.asyncio
async def test_callback_process_context_has_one_process_span(
    rabbitmq_connection, aio_pika_distributed_tracing, test_spans
):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    processed = asyncio.Event()
    active_span_names = []

    async def callback(message):
        async with message.process():
            active_span_names.append(tracer.current_span().name)
        processed.set()

    consumer_tag = await queue.consume(callback)
    await channel.default_exchange.publish(aio_pika.Message(b"payload"), routing_key=queue.name)
    await asyncio.wait_for(processed.wait(), timeout=2)
    await queue.cancel(consumer_tag)
    await asyncio.sleep(0)

    processes = [span for span in test_spans.spans if span.name == "rabbitmq.consume"]
    assert len(processes) == 1
    assert active_span_names == ["rabbitmq.consume"]
    assert processes[0].get_tag("rabbitmq.queue") == queue.name


@pytest.mark.asyncio
async def test_process_in_concurrent_task_started_by_callback_gets_its_own_span(
    rabbitmq_connection, aio_pika_distributed_tracing, test_spans
):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    entered_process = asyncio.Event()
    release_callback = asyncio.Event()
    tasks = []

    async def handle(message):
        async with message.process():
            entered_process.set()
            await release_callback.wait()

    async def callback(message):
        # Spawn a background task that enters message.process() while the callback span is still open.
        tasks.append(asyncio.create_task(handle(message)))
        await asyncio.wait_for(entered_process.wait(), timeout=2)
        release_callback.set()

    consumer_tag = await queue.consume(callback)
    await channel.default_exchange.publish(aio_pika.Message(b"payload"), routing_key=queue.name)
    await asyncio.wait_for(entered_process.wait(), timeout=2)
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=2)
    await queue.cancel(consumer_tag)

    processes = sorted(
        (span for span in test_spans.spans if span.name == "rabbitmq.consume"), key=lambda span: span.start_ns
    )
    publish = next(span for span in test_spans.spans if span.name == "rabbitmq.publish")
    assert len(processes) == 2
    assert processes[0].parent_id == publish.span_id
    assert processes[1].parent_id == publish.span_id


@pytest.mark.asyncio
async def test_process_context_is_active_during_cancellation(
    rabbitmq_connection, aio_pika_distributed_tracing, test_spans
):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    await channel.default_exchange.publish(aio_pika.Message(b"payload"), routing_key=queue.name)
    incoming = await queue.get(timeout=2)
    entered = asyncio.Event()

    async def process_message():
        async with incoming.process(requeue=False):
            assert tracer.current_span().name == "rabbitmq.consume"
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(process_message())
    await asyncio.wait_for(entered.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    process = next(span for span in test_spans.spans if span.name == "rabbitmq.consume")
    assert process.error == 1


@pytest.mark.asyncio
async def test_process_context_can_exit_in_another_task(rabbitmq_connection, test_spans):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    await channel.default_exchange.publish(aio_pika.Message(b"payload"), routing_key=queue.name)
    incoming = await queue.get(timeout=2)
    process = incoming.process()

    # An abandoned async generator that yields inside process() is closed this way by the event loop.
    await asyncio.create_task(process.__aenter__())
    await asyncio.create_task(process.__aexit__(None, None, None))

    assert incoming.processed
    assert [span.error for span in test_spans.spans if span.name == "rabbitmq.consume"] == [0]


@pytest.mark.asyncio
async def test_publish_failure_preserves_exception(rabbitmq_connection, aio_pika_distributed_tracing, test_spans):
    channel = await rabbitmq_connection.channel()
    exchange = aio_pika.Exchange(channel, "internal", internal=True)

    with pytest.raises(ValueError, match="Can not publish to internal exchange"):
        await exchange.publish(aio_pika.Message(b"payload"), routing_key="orders")

    span = next(span for span in test_spans.spans if span.name == "rabbitmq.publish")
    assert span.error == 1


@pytest.mark.asyncio
async def test_empty_get_and_queue_empty_emit_no_spans(rabbitmq_connection, aio_pika_distributed_tracing, test_spans):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)

    assert await queue.get(fail=False) is None
    with pytest.raises(aio_pika.exceptions.QueueEmpty):
        await queue.get(fail=True)

    assert not [span for span in test_spans.spans if span.name == "rabbitmq.get"]


@pytest.mark.asyncio
async def test_iterator_receive_covers_application_wait(rabbitmq_connection, aio_pika_distributed_tracing, test_spans):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)

    async def delayed_publish():
        await asyncio.sleep(0.05)
        await channel.default_exchange.publish(aio_pika.Message(b"payload"), routing_key=queue.name)

    async with queue.iterator() as iterator:
        publish_task = asyncio.create_task(delayed_publish())
        try:
            async for incoming in iterator:
                await incoming.ack()
                break
        finally:
            await publish_task

    receive = next(span for span in test_spans.spans if span.name == "rabbitmq.get")
    assert receive.duration >= 0.02
    assert receive.get_tag("messaging.destination.name") == queue.name
    assert not [span for span in test_spans.spans if span.name == "rabbitmq.consume"]


@pytest.mark.asyncio
async def test_iterator_timeout_and_end_emit_no_spans(rabbitmq_connection, aio_pika_distributed_tracing, test_spans):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)

    async with queue.iterator(timeout=0.05) as iterator:
        with pytest.raises(asyncio.TimeoutError):
            async for _ in iterator:
                pass

    assert not [span for span in test_spans.spans if span.name == "rabbitmq.get"]


@pytest.mark.asyncio
async def test_sync_callback(rabbitmq_connection, aio_pika_distributed_tracing, test_spans):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    processed = asyncio.Event()

    def callback(message):
        processed.set()

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        consumer_tag = await queue.consume(callback, no_ack=True)
        await channel.default_exchange.publish(aio_pika.Message(b"payload"), routing_key=queue.name)
        await asyncio.wait_for(processed.wait(), timeout=2)
    await queue.cancel(consumer_tag)
    await asyncio.sleep(0)

    processes = [span for span in test_spans.spans if span.name == "rabbitmq.consume"]
    assert len(processes) == 1


@pytest.mark.asyncio
async def test_receive_span_link_uses_ambient_parent(rabbitmq_connection, test_spans):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    message = aio_pika.Message(
        b"payload",
        headers={
            "x-datadog-trace-id": "1234",
            "x-datadog-parent-id": "5678",
        },
    )
    await channel.default_exchange.publish(message, routing_key=queue.name)

    with override_config("aio_pika", {"distributed_tracing_enabled": True, "propagation_as_span_links": True}):
        with tracer.trace("ambient") as ambient:
            incoming = await queue.get(timeout=2)
            await incoming.ack()

    receive = next(span for span in test_spans.spans if span.name == "rabbitmq.get")
    assert receive.parent_id == ambient.span_id
    assert [(link.trace_id, link.span_id) for link in receive._get_links()] == [(1234, 5678)]


@pytest.mark.asyncio
async def test_pull_and_process_under_active_local_span_parent_on_publish(
    rabbitmq_connection, aio_pika_distributed_tracing, test_spans
):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)

    with tracer.trace("local") as local:
        await channel.default_exchange.publish(aio_pika.Message(b"payload"), routing_key=queue.name)
        incoming = await queue.get(timeout=2)
        assert tracer.current_span() is local
        async with incoming.process():
            assert tracer.current_span().name == "rabbitmq.consume"
        assert tracer.current_span() is local

    publish = next(span for span in test_spans.spans if span.name == "rabbitmq.publish")
    receive = next(span for span in test_spans.spans if span.name == "rabbitmq.get")
    process = next(span for span in test_spans.spans if span.name == "rabbitmq.consume")
    assert publish.parent_id == local.span_id
    assert receive.parent_id == publish.span_id
    assert process.parent_id == publish.span_id
    assert receive.resource == "rabbitmq.get"


@pytest.mark.asyncio
async def test_republish_incoming_message_does_not_mutate_it(
    rabbitmq_connection, aio_pika_distributed_tracing, test_spans
):
    channel = await rabbitmq_connection.channel()
    source = await channel.declare_queue(exclusive=True, auto_delete=True)
    target = await channel.declare_queue(exclusive=True, auto_delete=True)
    with override_config("aio_pika", {"distributed_tracing_enabled": False}):
        await channel.default_exchange.publish(aio_pika.Message(b"payload"), routing_key=source.name)
    incoming = await source.get(timeout=2)
    headers_before = dict(incoming.headers)

    await channel.default_exchange.publish(incoming, routing_key=target.name)
    forwarded = await target.get(timeout=2)

    assert dict(incoming.headers) == headers_before
    assert forwarded.body == b"payload"
    assert "x-datadog-trace-id" in forwarded.headers


@pytest.mark.asyncio
async def test_restart_extraction_starts_linked_trace_with_baggage(
    rabbitmq_connection, aio_pika_distributed_tracing, test_spans
):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    with tracer.trace("producer") as producer:
        producer.context.set_baggage_item("tenant", "acme")
        await channel.default_exchange.publish(aio_pika.Message(b"payload"), routing_key=queue.name)
    publish = next(span for span in test_spans.spans if span.name == "rabbitmq.publish")

    with mock.patch.object(config, "_propagation_behavior_extract", _PROPAGATION_BEHAVIOR_RESTART):
        incoming = await queue.get(timeout=2)
        async with incoming.process():
            pass

    for name in ("rabbitmq.get", "rabbitmq.consume"):
        span = next(span for span in test_spans.spans if span.name == name)
        assert span.trace_id != publish.trace_id, name
        assert [(link.trace_id, link.span_id) for link in span._get_links()] == [(publish.trace_id, publish.span_id)], (
            name
        )
        assert span.context.get_baggage_item("tenant") == "acme", name


@pytest.mark.asyncio
async def test_restart_extraction_with_span_links_preserves_producer_link(
    rabbitmq_connection, aio_pika_distributed_tracing, test_spans
):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    await channel.default_exchange.publish(aio_pika.Message(b"payload"), routing_key=queue.name)
    publish = next(span for span in test_spans.spans if span.name == "rabbitmq.publish")

    with (
        mock.patch.object(config, "_propagation_behavior_extract", _PROPAGATION_BEHAVIOR_RESTART),
        override_config("aio_pika", {"propagation_as_span_links": True}),
    ):
        incoming = await queue.get(timeout=2)
        async with incoming.process():
            pass

    for name in ("rabbitmq.get", "rabbitmq.consume"):
        span = next(span for span in test_spans.spans if span.name == name)
        assert span.trace_id != publish.trace_id, name
        assert [(link.trace_id, link.span_id) for link in span._get_links()] == [(publish.trace_id, publish.span_id)], (
            name
        )


@pytest.mark.asyncio
async def test_baggage_only_message_preserves_active_local_parent(rabbitmq_connection, test_spans):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    await channel.default_exchange.publish(
        aio_pika.Message(b"payload", headers={"baggage": "tenant=acme"}),
        routing_key=queue.name,
    )

    with override_config("aio_pika", {"distributed_tracing_enabled": True}):
        with tracer.trace("local") as local:
            incoming = await queue.get(timeout=2)
            async with incoming.process():
                pass

    receive = next(span for span in test_spans.spans if span.name == "rabbitmq.get")
    process = next(span for span in test_spans.spans if span.name == "rabbitmq.consume")
    assert receive.parent_id == local.span_id
    assert process.parent_id == local.span_id


@pytest.mark.asyncio
async def test_port_set_by_callback_is_kept(rabbitmq_connection, aio_pika_distributed_tracing, test_spans):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue("ddtrace-aio-pika-callback-port", exclusive=True)
    processed = asyncio.Event()
    ports = []

    async def callback(message):
        span = tracer.current_span()
        ports.append(span.get_metric("network.destination.port"))
        span._set_attribute("network.destination.port", 9000)
        span.set_tag("out.host", "changed")
        processed.set()

    consumer_tag = await queue.consume(callback, no_ack=True)
    await channel.default_exchange.publish(aio_pika.Message(b"payload"), routing_key=queue.name)
    await asyncio.wait_for(processed.wait(), timeout=2)
    await queue.cancel(consumer_tag)
    await asyncio.sleep(0)

    (span,) = [span for span in test_spans.pop() if span.name == "rabbitmq.consume"]
    assert ports == [RABBITMQ_CONFIG["port"]]
    assert span.get_metric("network.destination.port") == 9000
    # The other connection tags are written again when the span finishes.
    assert span.get_tag("out.host") == RABBITMQ_CONFIG["host"]


@pytest.mark.asyncio
async def test_callable_object_callback(rabbitmq_connection, aio_pika_distributed_tracing, test_spans):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    processed = asyncio.Event()

    class Handler:
        async def __call__(self, message):
            async with message.process():
                processed.set()

    consumer_tag = await queue.consume(Handler())
    await channel.default_exchange.publish(aio_pika.Message(b"payload"), routing_key=queue.name)
    await asyncio.wait_for(processed.wait(), timeout=2)
    await queue.cancel(consumer_tag)
    await asyncio.sleep(0)

    processes = [span for span in test_spans.spans if span.name == "rabbitmq.consume"]
    publish = next(span for span in test_spans.spans if span.name == "rabbitmq.publish")
    assert len(processes) == 1
    assert processes[0].parent_id == publish.span_id


@pytest.mark.asyncio
async def test_closed_channel_does_not_break_processing(rabbitmq_connection, aio_pika_distributed_tracing, test_spans):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    await channel.default_exchange.publish(aio_pika.Message(b"payload"), routing_key=queue.name)
    incoming = await queue.get(timeout=2)
    await channel.close()

    body_ran = False
    with contextlib.suppress(aiormq.exceptions.ChannelInvalidStateError):
        async with incoming.process():
            body_ran = True

    assert body_ran
    assert any(span.name == "rabbitmq.consume" for span in test_spans.spans)


@pytest.mark.asyncio
async def test_consumer_side_propagation_can_be_disabled(rabbitmq_connection, aio_pika_distributed_tracing, test_spans):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    await channel.default_exchange.publish(aio_pika.Message(b"payload"), routing_key=queue.name)
    publish = next(span for span in test_spans.spans if span.name == "rabbitmq.publish")

    with override_config("aio_pika", {"distributed_tracing_enabled": False}):
        incoming = await queue.get(timeout=2)
        async with incoming.process():
            pass

    for name in ("rabbitmq.get", "rabbitmq.consume"):
        span = next(span for span in test_spans.spans if span.name == name)
        assert span.trace_id != publish.trace_id


@pytest.mark.asyncio
async def test_callback_span_link_mode(rabbitmq_connection, aio_pika_distributed_tracing, test_spans):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    processed = asyncio.Event()

    async def callback(message):
        async with message.process():
            pass
        processed.set()

    await channel.default_exchange.publish(aio_pika.Message(b"payload"), routing_key=queue.name)
    publish = next(span for span in test_spans.spans if span.name == "rabbitmq.publish")
    with override_config("aio_pika", {"propagation_as_span_links": True}):
        consumer_tag = await queue.consume(callback)
        await asyncio.wait_for(processed.wait(), timeout=2)
        await queue.cancel(consumer_tag)
        await asyncio.sleep(0)

    process = next(span for span in test_spans.spans if span.name == "rabbitmq.consume")
    assert process.trace_id != publish.trace_id
    assert [(link.trace_id, link.span_id) for link in process._get_links()] == [(publish.trace_id, publish.span_id)]


@pytest.mark.asyncio
async def test_robust_connection_consume_and_iterate(aio_pika_distributed_tracing, test_spans):
    connection = await aio_pika.connect_robust(AMQP_URL)
    try:
        channel = await connection.channel()
        # Not auto_delete: cancelling the only consumer would delete the queue before the second publish.
        queue = await channel.declare_queue(exclusive=True)
        processed = asyncio.Event()

        async def callback(message):
            async with message.process():
                processed.set()

        consumer_tag = await queue.consume(callback)
        await channel.default_exchange.publish(aio_pika.Message(b"push"), routing_key=queue.name)
        await asyncio.wait_for(processed.wait(), timeout=2)
        await queue.cancel(consumer_tag)

        await channel.default_exchange.publish(aio_pika.Message(b"pull"), routing_key=queue.name)
        async with queue.iterator() as iterator:
            async for incoming in iterator:
                await incoming.ack()
                break
    finally:
        await connection.close()

    publishes = [span for span in test_spans.spans if span.name == "rabbitmq.publish"]
    consume = next(span for span in test_spans.spans if span.name == "rabbitmq.consume")
    receives = [span for span in test_spans.spans if span.name == "rabbitmq.get"]
    assert consume.parent_id == publishes[0].span_id
    assert len(receives) == 1
    assert receives[0].parent_id == publishes[1].span_id
    assert receives[0].get_tag("out.host")
    # RobustQueue generates client-side anonymous names (amq_<uuid> or amq_0x<hex>); never leak them as resource.
    assert publishes[0].resource == "rabbitmq.publish"
    assert consume.resource == "rabbitmq.consume"
    assert receives[0].resource == "rabbitmq.get"


@pytest.mark.asyncio
async def test_cancelled_receive_wait_has_no_span(rabbitmq_connection, aio_pika_distributed_tracing, test_spans):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)

    async def wait_for_message():
        async with queue.iterator() as iterator:
            async for _ in iterator:
                pass

    task = asyncio.create_task(wait_for_message())
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not [span for span in test_spans.spans if span.name == "rabbitmq.get"]


@pytest.mark.asyncio
async def test_get_error_emits_error_span(rabbitmq_connection, test_spans):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    await channel.close()

    with pytest.raises(aiormq.exceptions.ChannelInvalidStateError):
        await queue.get(timeout=2)

    receive = next(span for span in test_spans.spans if span.name == "rabbitmq.get")
    assert receive.error == 1
    assert receive.get_tag("rabbitmq.queue") == queue.name


@pytest.mark.asyncio
async def test_registered_callback_stops_tracing_after_unpatch(
    rabbitmq_connection, aio_pika_distributed_tracing, test_spans
):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    processed = asyncio.Event()
    received_bodies = []
    dsm_events = []

    def record_receive(queue_name, headers, body, ctx):
        dsm_events.append(queue_name)

    async def callback(message):
        async with message.process():
            received_bodies.append(message.body)
        processed.set()

    core.on("rabbitmq.receive.post", record_receive)
    try:
        consumer_tag = await queue.consume(callback)
        unpatch()
        with override_global_config({"_data_streams_enabled": True}):
            await channel.default_exchange.publish(aio_pika.Message(b"after-unpatch"), routing_key=queue.name)
            await asyncio.wait_for(processed.wait(), timeout=2)
        await queue.cancel(consumer_tag)
        await asyncio.sleep(0)
    finally:
        core.reset_listeners("rabbitmq.receive.post", record_receive)

    assert received_bodies == [b"after-unpatch"]
    assert dsm_events == []
    assert not [span for span in test_spans.spans if span.name.startswith("rabbitmq.")]


@pytest.mark.asyncio
async def test_span_links_survive_consumer_header_mutation(
    rabbitmq_connection, aio_pika_distributed_tracing, test_spans
):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    processed = asyncio.Event()

    async def callback(message):
        async with message.process():
            message.headers.clear()
        processed.set()

    await channel.default_exchange.publish(aio_pika.Message(b"payload"), routing_key=queue.name)
    publish = next(span for span in test_spans.spans if span.name == "rabbitmq.publish")
    with override_config("aio_pika", {"propagation_as_span_links": True}):
        consumer_tag = await queue.consume(callback)
        await asyncio.wait_for(processed.wait(), timeout=2)
        await queue.cancel(consumer_tag)
        await asyncio.sleep(0)

    process = next(span for span in test_spans.spans if span.name == "rabbitmq.consume")
    assert [(link.trace_id, link.span_id) for link in process._get_links()] == [(publish.trace_id, publish.span_id)]


@pytest.mark.asyncio
async def test_background_task_does_not_retain_processing_message(rabbitmq_connection, aio_pika_distributed_tracing):
    channel = await rabbitmq_connection.channel()
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    await channel.default_exchange.publish(aio_pika.Message(b"payload"), routing_key=queue.name)
    incoming = await queue.get(timeout=2)
    release_worker = asyncio.Event()
    inherited_after_exit = []

    async def background_worker():
        await release_worker.wait()
        inherited_after_exit.append(_PROCESSING_MESSAGE.get())

    async with incoming.process():
        worker = asyncio.create_task(background_worker())

    release_worker.set()
    await asyncio.wait_for(worker, timeout=2)

    assert inherited_after_exit == [[]]


@pytest.mark.asyncio
async def test_root_publish_sampling_rule_sees_resource_and_tags(
    rabbitmq_connection, aio_pika_distributed_tracing, test_spans
):
    from ddtrace._trace.sampler import DatadogSampler
    from ddtrace._trace.sampling_rule import SamplingRule
    from ddtrace.constants import USER_REJECT

    channel = await rabbitmq_connection.channel()
    exchange = await channel.declare_exchange("ddtrace-aio-pika-sampling-test", aio_pika.ExchangeType.DIRECT)
    queue = await channel.declare_queue(exclusive=True, auto_delete=True)
    await queue.bind(exchange, routing_key="orders")

    previous_sampler = tracer._sampler
    tracer._sampler = DatadogSampler(
        rules=[
            SamplingRule(
                sample_rate=0.0,
                resource=exchange.name,
                tags={"rabbitmq.exchange": exchange.name},
            ),
            SamplingRule(sample_rate=1.0),
        ]
    )
    try:
        await exchange.publish(aio_pika.Message(b"payload"), routing_key="orders")
        incoming = await queue.get(timeout=2)
    finally:
        tracer._sampler = previous_sampler
        await exchange.delete(if_unused=False)

    publish = next(span for span in test_spans.spans if span.name == "rabbitmq.publish")
    assert publish.context.sampling_priority == USER_REJECT
    assert incoming.headers["x-datadog-sampling-priority"] == str(USER_REJECT)

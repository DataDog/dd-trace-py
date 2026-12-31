from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Iterator
from contextvars import ContextVar
import copy
from functools import wraps
from time import time_ns
from typing import Any
from typing import Optional

import pika
from pika.adapters.blocking_connection import BlockingChannel
from pika.spec import BasicProperties

from ddtrace.contrib import trace_utils
from ddtrace.contrib._events.rabbitmq import RabbitMQConsumeEvent
from ddtrace.contrib._events.rabbitmq import RabbitMQProducerEvent
from ddtrace.contrib.internal.trace_utils import unwrap
from ddtrace.contrib.internal.trace_utils import wrap
from ddtrace.ext import rabbitmq as rabbitmqx
from ddtrace.internal import core
from ddtrace.internal.logger import get_logger
from ddtrace.internal.schema.span_attribute_schema import SpanDirection
from ddtrace.internal.settings import env
from ddtrace.internal.settings._config import config
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils import set_argument_value
from ddtrace.internal.utils.formats import asbool
from ddtrace.internal.utils.version import parse_version


log = get_logger(__name__)


def get_version() -> str:
    return str(getattr(pika, "__version__", ""))


def _supported_versions() -> dict[str, str]:
    return {"pika": ">=1.0.0"}


PIKA_VERSION = parse_version(get_version())
# pika 1.5.0 adds the thread-safe pika.Connection adapter. Its Channel does not delegate publishes to
# pika.channel.Channel.
_HAS_THREAD_SAFE_CONNECTION = PIKA_VERSION >= (1, 5, 0)
_THREAD_SAFE_MODULE = "pika.adapters.thread_safe_connection"


config._add(  # type: ignore[no-untyped-call]
    "pika",
    {
        "distributed_tracing_enabled": asbool(env.get("DD_PIKA_DISTRIBUTED_TRACING", False)),
        "propagation_as_span_links": "pika" in config._propagation_as_span_links,
    },
)

# BlockingChannel delegates basic_publish and basic_get to the pika.channel.Channel it wraps. While a
# BlockingChannel call is in progress, the Channel wrappers pass through so the operation is traced once.
_IN_BLOCKING_CALL: ContextVar[bool] = ContextVar("ddtrace.pika.in_blocking_call", default=False)

_MessageCallback = Callable[[Any, Any, Any, Any], Any]


def _connection_details(channel: Any) -> tuple[Optional[str], Optional[int], Optional[str]]:
    """Return (host, port, vhost) from the channel's connection parameters.

    A BlockingChannel holds its pika.channel.Channel in _impl and a thread-safe Channel holds it in _channel; the
    Channel holds the connection that owns the parameters. Credentials live in a separate object and are never read.
    """
    impl = getattr(channel, "_impl", None) or getattr(channel, "_channel", None) or channel
    params = getattr(getattr(impl, "connection", None), "params", None)
    if params is None:
        return None, None, None
    raw_host = getattr(params, "host", None)
    raw_port = getattr(params, "port", None)
    raw_vhost = getattr(params, "virtual_host", None)
    return (
        str(raw_host) if raw_host else None,
        int(raw_port) if raw_port else None,
        str(raw_vhost) if raw_vhost else None,
    )


def _copy_properties(properties: Optional[BasicProperties]) -> Optional[BasicProperties]:
    """Return properties with their own headers dict, so injection never mutates the caller's objects."""
    if properties is None:
        return BasicProperties(headers={})
    try:
        outgoing = copy.copy(properties)
        outgoing.headers = dict(properties.headers or {})
    except (AttributeError, TypeError):
        log.debug(
            "pika: could not copy %s for header injection; publishing it unchanged",
            type(properties).__name__,
            exc_info=True,
        )
        return None
    return outgoing


def _publish(wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    exchange = str(get_argument_value(args, kwargs, 0, "exchange", optional=True) or "")
    routing_key = str(get_argument_value(args, kwargs, 1, "routing_key", optional=True) or "")
    body = get_argument_value(args, kwargs, 2, "body", optional=True)
    properties = get_argument_value(args, kwargs, 3, "properties", optional=True)

    # DSM writes its pathway header even when trace propagation is off, so either one needs a copy to inject into.
    distributed_tracing = trace_utils.distributed_tracing_enabled(config.pika)
    data_streams = config._data_streams_enabled
    headers = None
    outgoing_headers = None
    if distributed_tracing or data_streams:
        outgoing = _copy_properties(properties)
        if outgoing is not None:
            outgoing_headers = outgoing.headers
            args, kwargs = set_argument_value(args, kwargs, 3, "properties", outgoing, override_unset=True)
            if distributed_tracing:
                headers = outgoing_headers

    host, port, vhost = _connection_details(instance)
    raw_message_id = getattr(properties, "message_id", None)
    event = RabbitMQProducerEvent(
        messaging_operation=rabbitmqx.PUBLISH_OP,
        provider=rabbitmqx.PROVIDER,
        component=config.pika.integration_name,
        integration_config=config.pika,
        service=trace_utils.int_service(None, config.pika),
        distributed_headers=headers,
        exchange=exchange,
        routing_key=routing_key,
        destination=exchange or routing_key,
        messaging_op="send",
        message_id=str(raw_message_id) if raw_message_id is not None else None,
        host=host,
        port=port,
        vhost=vhost,
    )
    with core.context_with_event(event) as ctx:
        if data_streams:
            core.dispatch("rabbitmq.publish.start", (exchange, routing_key, outgoing_headers, body, ctx))
        return wrapped(*args, **kwargs)


def _traced_basic_publish(
    wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    if _IN_BLOCKING_CALL.get():
        return wrapped(*args, **kwargs)
    return _publish(wrapped, instance, args, kwargs)


def _traced_blocking_basic_publish(
    wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    token = _IN_BLOCKING_CALL.set(True)
    try:
        return _publish(wrapped, instance, args, kwargs)
    finally:
        _IN_BLOCKING_CALL.reset(token)


def _consume_event(
    operation_name: str,
    direction: SpanDirection,
    messaging_op: str,
    destination: str,
    channel: Any,
    queue: str,
    method: Any,
    properties: Any,
    activate: bool,
    start_ns: Optional[int] = None,
) -> RabbitMQConsumeEvent:
    exchange = getattr(method, "exchange", None)
    routing_key = getattr(method, "routing_key", None)
    redelivered = getattr(method, "redelivered", None)
    message_id = getattr(properties, "message_id", None)
    host, port, vhost = _connection_details(channel)
    return RabbitMQConsumeEvent(
        messaging_operation=operation_name,
        provider=rabbitmqx.PROVIDER,
        direction=direction,
        component=config.pika.integration_name,
        integration_config=config.pika,
        service=trace_utils.int_service(None, config.pika),
        activate=activate,
        exchange=str(exchange) if exchange is not None else None,
        routing_key=str(routing_key) if routing_key is not None else None,
        queue=queue or None,
        destination=destination,
        messaging_op=messaging_op,
        message_id=str(message_id) if message_id is not None else None,
        redelivered=bool(redelivered) if redelivered is not None else None,
        host=host,
        port=port,
        vhost=vhost,
        message_headers=getattr(properties, "headers", None) or None,
        propagation_as_span_links=bool(config.pika.propagation_as_span_links),
        start_ns=start_ns,
    )


def _process_event(channel: Any, queue: str, method: Any, properties: Any) -> RabbitMQConsumeEvent:
    destination = str(getattr(method, "exchange", None) or getattr(method, "routing_key", None) or "")
    return _consume_event(
        rabbitmqx.CONSUME_OP,
        SpanDirection.PROCESSING,
        "process",
        destination,
        channel,
        queue,
        method,
        properties,
        activate=True,
    )


def _receive_event(
    channel: Any, queue: str, method: Any, properties: Any, activate: bool, start_ns: Optional[int] = None
) -> RabbitMQConsumeEvent:
    return _consume_event(
        rabbitmqx.GET_OP,
        SpanDirection.INBOUND,
        "receive",
        queue,
        channel,
        queue,
        method,
        properties,
        activate=activate,
        start_ns=start_ns,
    )


def _dispatch_receive(queue: str, method: Any, properties: Any, body: Any, ctx: Any) -> None:
    if not config._data_streams_enabled:
        return
    # RabbitMQ treats an empty queue name as the last queue declared on the channel. On the default exchange the
    # routing key names that queue; on a named exchange the queue is unknown, so no checkpoint is recorded.
    queue_name = queue
    if not queue_name and not getattr(method, "exchange", None):
        queue_name = str(getattr(method, "routing_key", None) or "")
    if not queue_name:
        return
    core.dispatch("rabbitmq.receive.post", (queue_name, getattr(properties, "headers", None), body, ctx))


def _is_pika_internal_callback(callback: Any) -> bool:
    # Adapters such as TwistedChannel register their own closure, which only hands the message to an application-side
    # queue; the application handles it later, outside the callback.
    return str(getattr(callback, "__module__", None) or "").startswith("pika.")


def _is_thread_safe_channel_callback(callback: Any) -> bool:
    # The thread-safe Channel registers its own closure on the underlying Channel and runs the application's callback
    # on a worker thread; that callback, and its basic_get, are traced at the thread-safe Channel instead.
    return getattr(callback, "__module__", None) == _THREAD_SAFE_MODULE


def _traced_callback(callback: _MessageCallback, queue: str, receive: bool) -> _MessageCallback:
    # A callback that pika defines itself does not run application code, so it gets a receive span that is not
    # activated instead of a processing span.
    internal = _is_pika_internal_callback(callback)

    @wraps(callback)
    def traced(channel: Any, method: Any, properties: Any, body: Any) -> Any:
        if not getattr(pika, "_datadog_patch", False):
            return callback(channel, method, properties, body)
        if receive or internal:
            event = _receive_event(channel, queue, method, properties, activate=not internal)
        else:
            event = _process_event(channel, queue, method, properties)
        with core.context_with_event(event) as ctx:
            _dispatch_receive(queue, method, properties, body, ctx)
            return callback(channel, method, properties, body)

    return traced


def _is_blocking_channel_callback(callback: Any) -> bool:
    # BlockingChannel registers its own bound method on the underlying Channel and calls the application's
    # callback later from its own dispatch loop; that application callback is wrapped in BlockingChannel.basic_consume.
    return isinstance(getattr(callback, "__self__", None), BlockingChannel)


def _traced_basic_consume(
    wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    queue = str(get_argument_value(args, kwargs, 0, "queue", optional=True) or "")
    callback = get_argument_value(args, kwargs, 1, "on_message_callback", optional=True)
    if (
        callable(callback)
        and not _is_blocking_channel_callback(callback)
        and not _is_thread_safe_channel_callback(callback)
    ):
        args, kwargs = set_argument_value(
            args, kwargs, 1, "on_message_callback", _traced_callback(callback, queue, receive=False)
        )
    return wrapped(*args, **kwargs)


def _traced_basic_get(wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    if _IN_BLOCKING_CALL.get():
        return wrapped(*args, **kwargs)
    queue = str(get_argument_value(args, kwargs, 0, "queue", optional=True) or "")
    callback = get_argument_value(args, kwargs, 1, "callback", optional=True)
    if callable(callback) and not _is_thread_safe_channel_callback(callback):
        args, kwargs = set_argument_value(args, kwargs, 1, "callback", _traced_callback(callback, queue, receive=True))
    return wrapped(*args, **kwargs)


def _traced_blocking_basic_get(
    wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    """Trace a basic_get that returns (method, properties, body), on BlockingChannel and the thread-safe Channel."""
    queue = str(get_argument_value(args, kwargs, 0, "queue", optional=True) or "")
    start_ns = time_ns()
    token = _IN_BLOCKING_CALL.set(True)
    try:
        result = wrapped(*args, **kwargs)
    except Exception:
        with core.context_with_event(_receive_event(instance, queue, None, None, activate=False, start_ns=start_ns)):
            raise
    finally:
        _IN_BLOCKING_CALL.reset(token)

    method, properties, body = result
    # An empty queue returns (None, None, None): nothing was received.
    if method is None:
        return result
    with core.context_with_event(
        _receive_event(instance, queue, method, properties, activate=False, start_ns=start_ns)
    ) as ctx:
        _dispatch_receive(queue, method, properties, body, ctx)
    return result


def _traced_consume_generator(
    consumer: Iterator[tuple[Any, Any, Any]], channel: Any, queue: str
) -> Generator[tuple[Any, Any, Any], None, None]:
    try:
        while True:
            start_ns = time_ns()
            try:
                item = next(consumer)
            except StopIteration:
                return
            except Exception:
                if getattr(pika, "_datadog_patch", False):
                    with core.context_with_event(
                        _receive_event(channel, queue, None, None, activate=False, start_ns=start_ns)
                    ):
                        raise
                raise

            method, properties, body = item
            # An inactivity_timeout yields (None, None, None): nothing was received.
            if method is not None and getattr(pika, "_datadog_patch", False):
                with core.context_with_event(
                    _receive_event(channel, queue, method, properties, activate=False, start_ns=start_ns)
                ) as ctx:
                    _dispatch_receive(queue, method, properties, body, ctx)
            yield item
    finally:
        # Closing the outer generator (break + close(), or garbage collection) closes pika's generator too.
        close = getattr(consumer, "close", None)
        if close is not None:
            close()


def _traced_blocking_consume(
    wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Generator[tuple[Any, Any, Any], None, None]:
    queue = str(get_argument_value(args, kwargs, 0, "queue", optional=True) or "")
    return _traced_consume_generator(wrapped(*args, **kwargs), instance, queue)


def patch() -> None:
    if getattr(pika, "_datadog_patch", False):
        return

    # Channel is the base channel of every asynchronous adapter (select, asyncio, tornado, gevent, twisted). Twisted
    # hands deliveries to an application queue, so its consumers get receive spans rather than processing spans.
    wrap("pika.channel", "Channel.basic_publish", _traced_basic_publish)
    wrap("pika.channel", "Channel.basic_consume", _traced_basic_consume)
    wrap("pika.channel", "Channel.basic_get", _traced_basic_get)
    # BlockingChannel wraps a Channel. Its publish span also covers the flush and the publisher-confirm wait, its
    # basic_get returns the message, and its consumer callbacks and consume() generator run in the application thread.
    wrap("pika.adapters.blocking_connection", "BlockingChannel.basic_publish", _traced_blocking_basic_publish)
    wrap("pika.adapters.blocking_connection", "BlockingChannel.basic_consume", _traced_basic_consume)
    wrap("pika.adapters.blocking_connection", "BlockingChannel.basic_get", _traced_blocking_basic_get)
    wrap("pika.adapters.blocking_connection", "BlockingChannel.consume", _traced_blocking_consume)
    if _HAS_THREAD_SAFE_CONNECTION:
        # The thread-safe Channel marshals publishes itself, returns basic_get results to the calling thread, and runs
        # consumer callbacks on a worker thread.
        wrap(_THREAD_SAFE_MODULE, "Channel.basic_publish", _publish)
        wrap(_THREAD_SAFE_MODULE, "Channel.basic_consume", _traced_basic_consume)
        wrap(_THREAD_SAFE_MODULE, "Channel.basic_get", _traced_blocking_basic_get)

    pika._datadog_patch = True


def unpatch() -> None:
    if not getattr(pika, "_datadog_patch", False):
        return

    unwrap(pika.channel.Channel, "basic_publish")
    unwrap(pika.channel.Channel, "basic_consume")
    unwrap(pika.channel.Channel, "basic_get")
    unwrap(BlockingChannel, "basic_publish")
    unwrap(BlockingChannel, "basic_consume")
    unwrap(BlockingChannel, "basic_get")
    unwrap(BlockingChannel, "consume")
    if _HAS_THREAD_SAFE_CONNECTION:
        thread_safe_channel = pika.adapters.thread_safe_connection.Channel
        unwrap(thread_safe_channel, "basic_publish")
        unwrap(thread_safe_channel, "basic_consume")
        unwrap(thread_safe_channel, "basic_get")

    pika._datadog_patch = False

import asyncio
from collections.abc import AsyncGenerator
from collections.abc import Awaitable
from collections.abc import Callable
from collections.abc import Generator
from contextlib import asynccontextmanager
from contextlib import contextmanager
from contextvars import ContextVar
import copy
from functools import wraps
import inspect
import re
from time import time_ns
from typing import Any
from typing import Optional
from typing import Union
from typing import cast

import aio_pika

from ddtrace.contrib import trace_utils
from ddtrace.contrib._events.messaging import MessagingConsumeEvent
from ddtrace.contrib._events.messaging import MessagingProducerEvent
from ddtrace.contrib.internal.trace_utils import unwrap
from ddtrace.contrib.internal.trace_utils import wrap
from ddtrace.ext import net
from ddtrace.ext import rabbitmq as rabbitmqx
from ddtrace.internal import core
from ddtrace.internal.core.events.update import ContextUpdateEvent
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
    return str(aio_pika.__version__)


def _supported_versions() -> dict[str, str]:
    return {"aio_pika": ">=9.0.0"}


AIO_PIKA_VERSION = parse_version(get_version())
_HAS_ROBUST_ANEXT = AIO_PIKA_VERSION >= (9, 6, 0)
_HAS_ENSURE_AWAITABLE = AIO_PIKA_VERSION >= (9, 1, 0)
if _HAS_ENSURE_AWAITABLE:
    from aio_pika.tools import ensure_awaitable


config._add(
    "aio_pika",
    {
        "distributed_tracing_enabled": asbool(env.get("DD_AIO_PIKA_DISTRIBUTED_TRACING", False)),
        "propagation_as_span_links": "aio_pika" in config._propagation_as_span_links,
    },
)

# Task-local mutable [message, task] marker to suppress a nested message.process() span inside a traced
# callback without suppressing background tasks or retaining message references after exit.
_PROCESSING_MESSAGE: ContextVar[Optional[list[Any]]] = ContextVar("ddtrace.aio_pika.processing_message", default=None)


def _connection_tags(owner: Any) -> dict[str, Any]:
    """Return the host, port and vhost tags from owner's connection URL without credentials.

    Messages, and every object on aio-pika 9.x, hold an aiormq channel (connection attribute). Exchanges and
    queues on aio-pika 10 hold an aio_pika.Channel (_connection attribute). aio-pika 10 raises from
    IncomingMessage.channel once the channel is closed, so either failure yields no details.
    """
    try:
        channel = owner.channel
        connection = getattr(channel, "connection", None) or getattr(channel, "_connection", None)
        url = getattr(connection, "url", None)
    except (AttributeError, aio_pika.exceptions.ChannelInvalidStateError):
        log.debug("aio_pika: could not read connection details from %s", type(owner).__name__, exc_info=True)
        return {}
    if url is None:
        return {}

    raw_host = getattr(url, "host", None)
    raw_port = getattr(url, "port", None)
    raw_path = getattr(url, "path", None)
    tags: dict[str, Any] = {}
    if raw_host:
        tags[net.TARGET_HOST] = str(raw_host)
    if raw_port:
        tags[net.TARGET_PORT] = int(raw_port)
    if raw_path:
        tags[rabbitmqx.VHOST] = raw_path[1:] if raw_path.startswith("/") and len(raw_path) > 1 else raw_path
    return tags


# RabbitMQ server-named queues (amq.gen-*, direct reply-to) and aio-pika RobustQueue
# client-generated anonymous queues: 9.0.0 uses amq_0x<hex>, 9.6.2+ / 10.x uses amq_<uuid4().hex>.
_ROBUST_ANON_QUEUE_RE = re.compile(r"^amq_(?:0x[0-9a-f]{1,32}|[0-9a-f]{32})$")


def _safe_resource(destination: str) -> Optional[str]:
    if (
        not destination
        or destination.startswith(("amq.gen-", "amq.rabbitmq.reply-to"))
        or _ROBUST_ANON_QUEUE_RE.match(destination)
    ):
        return None
    return destination


def _copy_for_injection(message: Any) -> Optional[Any]:
    """Return a copy of message with its own headers dict, so injection never mutates the caller's message.

    aio-pika's publish reads only the message body and properties, so the copy is equivalent on the wire.
    publish accepts any AbstractMessage; one that cannot be copied or has read-only headers is published
    unchanged, without propagation.
    """
    try:
        outgoing = copy.copy(message)
        outgoing.headers = dict(getattr(message, "headers", None) or {})
    except (AttributeError, TypeError):
        log.debug(
            "aio_pika: could not copy %s for header injection; publishing it unchanged",
            type(message).__name__,
            exc_info=True,
        )
        return None
    return outgoing


@contextmanager
def _message_context(
    event: Union[MessagingConsumeEvent, MessagingProducerEvent],
) -> Generator[core.ExecutionContext[Any], None, None]:
    """Open the context of a message, and report its tags at the end too, so that they replace values of user code.

    Only the port is reported once, so a value that user code sets stays.
    """
    port = event.tags.pop(net.TARGET_PORT, None)
    with core.context_with_event(event) as ctx:
        if port is not None:
            core.dispatch_event(ContextUpdateEvent(context=ctx, tags={net.TARGET_PORT: port}))
        try:
            yield ctx
        finally:
            core.dispatch_event(ContextUpdateEvent(context=ctx, tags={**event.tags}))


async def _traced_publish(
    wrapped: Callable[..., Awaitable[Any]], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    message = get_argument_value(args, kwargs, 0, "message")
    routing_key = str(get_argument_value(args, kwargs, 1, "routing_key"))
    exchange = str(getattr(instance, "name", ""))
    destination = exchange or routing_key

    # DSM writes its pathway header even when trace propagation is off, so either one needs a copy to inject into.
    distributed_tracing = trace_utils.distributed_tracing_enabled(config.aio_pika)
    data_streams = config._data_streams_enabled
    headers = None
    outgoing_headers = None
    if distributed_tracing or data_streams:
        outgoing = _copy_for_injection(message)
        if outgoing is not None:
            outgoing_headers = outgoing.headers
            args, kwargs = set_argument_value(args, kwargs, 0, "message", outgoing)
            if distributed_tracing:
                headers = outgoing_headers

    raw_message_id = getattr(message, "message_id", None)
    event = MessagingProducerEvent(
        messaging_operation=rabbitmqx.PUBLISH_OP,
        provider=rabbitmqx.PROVIDER,
        component=config.aio_pika.integration_name,
        integration_config=config.aio_pika,
        service=trace_utils.int_service(None, config.aio_pika),
        distributed_headers=headers,
        resource=_safe_resource(destination),
        messaging_system=rabbitmqx.PROVIDER,
        destination=destination,
        messaging_op="send",
        message_id=str(raw_message_id) if raw_message_id is not None else None,
        tags={
            rabbitmqx.EXCHANGE: exchange,
            rabbitmqx.ROUTING_KEY: routing_key,
            **_connection_tags(instance),
        },
    )
    with _message_context(event) as ctx:
        if data_streams:
            core.dispatch(
                "rabbitmq.publish.start",
                (exchange, routing_key, outgoing_headers, getattr(message, "body", None), ctx),
            )
        return await wrapped(*args, **kwargs)


@contextmanager
def _mark_processing(message: Any) -> Generator[None, None, None]:
    """Track the active message and task to avoid duplicate nested message.process() spans."""
    marker: list[Any] = [message, asyncio.current_task()]
    token = _PROCESSING_MESSAGE.set(marker)
    try:
        yield
    finally:
        marker.clear()
        try:
            _PROCESSING_MESSAGE.reset(token)
        except ValueError:
            # process() can exit in another task, e.g. when an abandoned async generator is closed.
            log.debug("aio_pika: processing marker was set in a different context")


def _consume_event(
    operation_name: str,
    direction: SpanDirection,
    messaging_op: str,
    destination: str,
    message: Any,
    queue: str = "",
    connection_owner: Any = None,
    activate: bool = True,
    start_ns: Optional[int] = None,
) -> MessagingConsumeEvent:
    exchange = getattr(message, "exchange", None) if message is not None else None
    routing_key = getattr(message, "routing_key", None) if message is not None else None
    message_id = getattr(message, "message_id", None) if message is not None else None
    redelivered = getattr(message, "redelivered", None) if message is not None else None
    message_headers = getattr(message, "headers", None) if message is not None else None
    tags = _connection_tags(message if message is not None else connection_owner)
    if exchange is not None:
        tags[rabbitmqx.EXCHANGE] = str(exchange)
    if routing_key is not None:
        tags[rabbitmqx.ROUTING_KEY] = str(routing_key)
    if queue:
        tags[rabbitmqx.QUEUE] = queue
    if redelivered is not None:
        tags[rabbitmqx.REDELIVERED] = "true" if redelivered else "false"
    event = MessagingConsumeEvent(
        messaging_operation=operation_name,
        provider=rabbitmqx.PROVIDER,
        direction=direction,
        component=config.aio_pika.integration_name,
        integration_config=config.aio_pika,
        service=trace_utils.int_service(None, config.aio_pika),
        activate=activate,
        resource=_safe_resource(destination),
        messaging_system=rabbitmqx.PROVIDER,
        destination=destination,
        messaging_op=messaging_op,
        message_id=str(message_id) if message_id is not None else None,
        tags=tags,
        message_headers=[dict(message_headers)] if message_headers else [],
        propagation_as_span_links=bool(config.aio_pika.propagation_as_span_links),
        use_context_without_ids=True,
    )
    event.start_ns = start_ns
    return event


def _process_event(message: Any, queue: str = "") -> MessagingConsumeEvent:
    destination = str(getattr(message, "exchange", None) or getattr(message, "routing_key", None) or "")
    return _consume_event(
        rabbitmqx.CONSUME_OP,
        SpanDirection.PROCESSING,
        "process",
        destination,
        message,
        queue=queue,
    )


def _receive_event(
    instance: Any, message: Any, destination: str, start_ns: Optional[int] = None
) -> MessagingConsumeEvent:
    return _consume_event(
        rabbitmqx.GET_OP,
        SpanDirection.INBOUND,
        "receive",
        destination,
        message,
        queue=destination,
        connection_owner=getattr(instance, "_amqp_queue", instance),
        activate=False,
        start_ns=start_ns,
    )


async def _call_callback(callback: Callable[[Any], Any], message: Any) -> Any:
    result = callback(message)
    if inspect.isawaitable(result):
        return await result
    return result


def _dispatch_receive(queue: str, message: Any, ctx: Any) -> None:
    if not config._data_streams_enabled:
        return
    # An unnamed queue falls back to the routing key, which names the queue on the default exchange.
    queue_name = queue or str(getattr(message, "routing_key", None) or "")
    core.dispatch(
        "rabbitmq.receive.post",
        (queue_name, getattr(message, "headers", None), getattr(message, "body", None), ctx),
    )


def _traced_callback(callback: Callable[[Any], Any], queue: str) -> Callable[[Any], Awaitable[Any]]:
    @wraps(callback)
    async def traced(message: Any) -> Any:
        if not getattr(aio_pika, "_datadog_patch", False):
            return await _call_callback(callback, message)
        with _mark_processing(message), _message_context(_process_event(message, queue)) as ctx:
            _dispatch_receive(queue, message, ctx)
            return await _call_callback(callback, message)

    return traced


async def _traced_queue_consume(
    wrapped: Callable[..., Awaitable[Any]], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    callback = cast(Callable[[Any], Any], get_argument_value(args, kwargs, 0, "callback"))
    if (
        isinstance(getattr(callback, "__self__", None), aio_pika.queue.QueueIterator)
        and getattr(callback, "__name__", "") == "on_message"
    ):
        # The iterator path is traced when the application pulls the message in __anext__.
        return await wrapped(*args, **kwargs)
    if _HAS_ENSURE_AWAITABLE:
        # Apply aio-pika's own adapter first, so a sync callback still gets its deprecation warning.
        callback = ensure_awaitable(callback)
    traced = _traced_callback(callback, str(getattr(instance, "name", "")))
    args, kwargs = set_argument_value(args, kwargs, 0, "callback", traced)
    return await wrapped(*args, **kwargs)


async def _receive(
    wrapped: Callable[..., Awaitable[Any]],
    instance: Any,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    destination: str,
    ignored_exceptions: tuple[type[BaseException], ...],
) -> Any:
    start_ns = time_ns()
    try:
        message = await wrapped(*args, **kwargs)
    except ignored_exceptions:
        raise
    except BaseException:
        with _message_context(_receive_event(instance, None, destination, start_ns=start_ns)):
            raise

    if message is None:
        return None

    with _message_context(_receive_event(instance, message, destination, start_ns=start_ns)) as ctx:
        _dispatch_receive(destination, message, ctx)
    return message


async def _traced_get(
    wrapped: Callable[..., Awaitable[Any]], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    destination = str(getattr(instance, "name", ""))
    return await _receive(
        wrapped,
        instance,
        args,
        kwargs,
        destination,
        (asyncio.CancelledError, aio_pika.exceptions.QueueEmpty),
    )


async def _traced_anext(
    wrapped: Callable[..., Awaitable[Any]], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    destination = str(getattr(getattr(instance, "_amqp_queue", None), "name", ""))
    return await _receive(
        wrapped,
        instance,
        args,
        kwargs,
        destination,
        (StopAsyncIteration, asyncio.CancelledError, asyncio.TimeoutError),
    )


@asynccontextmanager
async def _traced_process(
    wrapped: Callable[..., Any], instance: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> AsyncGenerator[Any, None]:
    original = wrapped(*args, **kwargs)
    covering = _PROCESSING_MESSAGE.get()
    if covering and covering[0] is instance and covering[1] is asyncio.current_task():
        async with original as incoming:
            yield incoming
        return

    with _mark_processing(instance), _message_context(_process_event(instance)):
        async with original as incoming:
            yield incoming


def patch() -> None:
    if getattr(aio_pika, "_datadog_patch", False):
        return

    wrap("aio_pika.exchange", "Exchange.publish", _traced_publish)
    # AMQP deliveries do not name their queue, so push callbacks are wrapped once in Queue.consume.
    wrap("aio_pika.queue", "Queue.consume", _traced_queue_consume)
    wrap("aio_pika.queue", "Queue.get", _traced_get)
    wrap("aio_pika.queue", "QueueIterator.__anext__", _traced_anext)
    # On >= 9.6.0 RobustQueueIterator overrides __anext__ without calling super(), so both iterators must be wrapped.
    if _HAS_ROBUST_ANEXT:
        wrap("aio_pika.robust_queue", "RobustQueueIterator.__anext__", _traced_anext)
    wrap("aio_pika.message", "IncomingMessage.process", _traced_process)

    aio_pika._datadog_patch = True


def unpatch() -> None:
    if not getattr(aio_pika, "_datadog_patch", False):
        return

    unwrap(aio_pika.exchange.Exchange, "publish")
    unwrap(aio_pika.queue.Queue, "consume")
    unwrap(aio_pika.queue.Queue, "get")
    unwrap(aio_pika.queue.QueueIterator, "__anext__")
    if _HAS_ROBUST_ANEXT:
        unwrap(aio_pika.robust_queue.RobustQueueIterator, "__anext__")
    unwrap(aio_pika.message.IncomingMessage, "process")

    aio_pika._datadog_patch = False

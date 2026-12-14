import sys
from typing import Any

from ddtrace.contrib.internal.kombu.utils import HEADER_POS
from ddtrace.contrib.internal.kombu.utils import PUBLISH_BODY_IDX
from ddtrace.contrib.internal.kombu.utils import get_exchange_from_args
from ddtrace.contrib.internal.kombu.utils import get_routing_key_from_args
from ddtrace.internal import core
from ddtrace.internal import datastreams as _datastreams
from ddtrace.internal.datastreams.celery import hooks_active as celery_hooks_active
from ddtrace.internal.datastreams.processor import PROPAGATION_KEY_BASE_64
from ddtrace.internal.datastreams.processor import DsmPathwayCodec
from ddtrace.internal.datastreams.utils import _calculate_byte_size
from ddtrace.internal.logger import get_logger


log = get_logger(__name__)

_CELERY_EVENTS_EXCHANGE = "celeryev"
_CELERY_PIDBOX_SUFFIX = ".pidbox"

_CELERY_TASK_HEADER = "task"


def _celery_instrumented() -> bool:
    if celery_hooks_active():
        return True
    celery = sys.modules.get("celery")
    return bool(getattr(getattr(celery, "Celery", None), "__datadog_patch", False))


def _skip_celery_internal_exchange(exchange: Any) -> bool:
    return is_celery_internal_exchange(exchange) and _celery_instrumented()


def is_celery_internal_exchange(exchange: Any) -> bool:
    return isinstance(exchange, str) and (
        exchange == _CELERY_EVENTS_EXCHANGE or exchange.endswith(_CELERY_PIDBOX_SUFFIX)
    )


def _checkpointed_by_celery(headers: Any) -> bool:
    return (
        isinstance(headers, dict)
        and _CELERY_TASK_HEADER in headers
        and PROPAGATION_KEY_BASE_64 in headers
        and _celery_instrumented()
    )


def handle_kombu_produce(args, kwargs, span):
    p = _datastreams.data_streams_processor()
    if p is None:
        return

    if _checkpointed_by_celery(args[HEADER_POS]):
        return
    routing_key = get_routing_key_from_args(args)
    exchange = get_exchange_from_args(args)
    if _skip_celery_internal_exchange(exchange):
        return
    payload_size = 0
    payload_size += _calculate_byte_size(args[HEADER_POS])
    payload_size += _calculate_byte_size(args[PUBLISH_BODY_IDX])

    has_routing_key = str(bool(routing_key)).lower()

    # On the default (unnamed) exchange, the routing key is the destination queue name.
    if not exchange and routing_key:
        pathway_tags = ["direction:out", f"topic:{routing_key}", "type:rabbitmq"]
    else:
        pathway_tags = []
        for prefix, value in [
            ("direction", "out"),
            ("exchange", exchange),
            ("has_routing_key", has_routing_key),
            ("type", "rabbitmq"),
        ]:
            if value is not None:
                pathway_tags.append(f"{prefix}:{value}")

    ctx = p.set_checkpoint(pathway_tags, payload_size=payload_size, span=span)
    DsmPathwayCodec.encode(ctx, args[HEADER_POS])


def handle_kombu_consume(instance, message, span):
    p = _datastreams.data_streams_processor()
    if p is None:
        return

    if _skip_celery_internal_exchange((message.delivery_info or {}).get("exchange")):
        return
    payload_size = 0
    payload_size += _calculate_byte_size(message.body)
    payload_size += _calculate_byte_size(message.headers)

    ctx = DsmPathwayCodec.decode(message.headers, p)
    queue = instance.queues[0].name if len(instance.queues) > 0 else ""
    ctx.set_checkpoint(["direction:in", f"topic:{queue}", "type:rabbitmq"], payload_size=payload_size, span=span)


# Subscribed unconditionally so remote config can enable DSM at runtime; each
# handler is a no-op while data_streams_processor() is None.
core.on("kombu.amqp.publish.pre", handle_kombu_produce)
core.on("kombu.amqp.receive.post", handle_kombu_consume)

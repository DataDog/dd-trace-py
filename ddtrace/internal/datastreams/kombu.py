from typing import Any

from ddtrace.contrib.internal.kombu.utils import HEADER_POS
from ddtrace.contrib.internal.kombu.utils import PUBLISH_BODY_IDX
from ddtrace.contrib.internal.kombu.utils import get_exchange_from_args
from ddtrace.contrib.internal.kombu.utils import get_routing_key_from_args
from ddtrace.internal import core
from ddtrace.internal import datastreams as _datastreams
from ddtrace.internal.datastreams.processor import PROPAGATION_KEY_BASE_64
from ddtrace.internal.datastreams.processor import DsmPathwayCodec
from ddtrace.internal.datastreams.utils import PRODUCE_CHECKPOINT_KEY
from ddtrace.internal.datastreams.utils import _calculate_byte_size
from ddtrace.internal.logger import get_logger


log = get_logger(__name__)


def _is_control_exchange(exchange: Any) -> bool:
    return isinstance(exchange, str) and (exchange == "celeryev" or exchange.endswith(".pidbox"))


def handle_kombu_produce(args, kwargs, span):
    p = _datastreams.data_streams_processor()
    if p is None:
        return

    pathway, pathway_hash = core.find_item(PRODUCE_CHECKPOINT_KEY, default=(None, None))
    if pathway is not None and args[HEADER_POS].get(PROPAGATION_KEY_BASE_64) == pathway:
        if span is not None:
            span._set_attribute("pathway.hash", str(pathway_hash))
        return
    routing_key = get_routing_key_from_args(args)
    exchange = get_exchange_from_args(args)
    if _is_control_exchange(exchange):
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

    if _is_control_exchange((message.delivery_info or {}).get("exchange")):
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

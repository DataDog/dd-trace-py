from typing import Any
from typing import Optional

from ddtrace.internal import core
from ddtrace.internal.datastreams.processor import DsmPathwayCodec
from ddtrace.internal.datastreams.utils import _calculate_byte_size
from ddtrace.internal.span_bus import find_span_on_context


# The integration dispatches these events only while DSM is enabled.


def _payload_size(body: Any, headers: Optional[dict[str, Any]]) -> int:
    return _calculate_byte_size(body or b"") + _calculate_byte_size(headers or {})


def handle_aio_pika_publish(
    exchange: str, routing_key: str, headers: Optional[dict[str, Any]], body: Any, ctx: Any
) -> None:
    from . import data_streams_processor as processor

    # Same pathway tags as the kombu integration, so producers on either AMQP client link to the same consumers.
    # On the default (unnamed) exchange, the routing key is the destination queue name.
    if not exchange and routing_key:
        pathway_tags = ["direction:out", f"topic:{routing_key}", "type:rabbitmq"]
    else:
        pathway_tags = [
            "direction:out",
            f"exchange:{exchange}",
            f"has_routing_key:{str(bool(routing_key)).lower()}",
            "type:rabbitmq",
        ]

    if (p := processor()) is not None:
        pathway_ctx = p.set_checkpoint(
            pathway_tags, payload_size=_payload_size(body, headers), span=find_span_on_context(ctx)
        )
        if headers is not None:
            DsmPathwayCodec.encode(pathway_ctx, headers)


def handle_aio_pika_receive(queue: str, message: Any, ctx: Any) -> None:
    from . import data_streams_processor as processor

    if (p := processor()) is not None:
        headers = getattr(message, "headers", None) or {}
        pathway_ctx = DsmPathwayCodec.decode(headers, p)
        pathway_ctx.set_checkpoint(
            ["direction:in", f"topic:{queue}", "type:rabbitmq"],
            payload_size=_payload_size(getattr(message, "body", None), headers),
            span=find_span_on_context(ctx),
        )


# Subscribed unconditionally so remote config can enable DSM at runtime; each
# handler is a no-op while data_streams_processor() is None.
core.on("aio_pika.publish.start", handle_aio_pika_publish)
core.on("aio_pika.receive.post", handle_aio_pika_receive)

from typing import Any
from typing import Optional

from ddtrace.internal import core
from ddtrace.internal import datastreams as _datastreams
from ddtrace.internal.datastreams.processor import DsmPathwayCodec
from ddtrace.internal.datastreams.utils import _calculate_byte_size
from ddtrace.internal.span_bus import find_span_on_context


# The integration dispatches these events only while DSM is enabled.


def _payload_size(body: Any, headers: Optional[dict[str, Any]]) -> int:
    return _calculate_byte_size(body or b"") + _calculate_byte_size(headers or {})


def handle_rabbitmq_publish(
    exchange: str, routing_key: str, headers: Optional[dict[str, Any]], body: Any, ctx: Any
) -> None:
    if (p := _datastreams.data_streams_processor()) is None:
        return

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

    pathway_ctx = p.set_checkpoint(
        pathway_tags, payload_size=_payload_size(body, headers), span=find_span_on_context(ctx)
    )
    if headers is not None:
        DsmPathwayCodec.encode(pathway_ctx, headers)


def handle_rabbitmq_receive(queue: str, headers: Optional[dict[str, Any]], body: Any, ctx: Any) -> None:
    if (p := _datastreams.data_streams_processor()) is None:
        return

    raw_headers = headers or {}
    pathway_ctx = DsmPathwayCodec.decode(raw_headers, p)
    pathway_ctx.set_checkpoint(
        ["direction:in", f"topic:{queue}", "type:rabbitmq"],
        payload_size=_payload_size(body, raw_headers),
        span=find_span_on_context(ctx),
    )


# Subscribed unconditionally so remote config can enable DSM at runtime; each
# handler is a no-op while data_streams_processor() is None.
core.on("rabbitmq.publish.start", handle_rabbitmq_publish)
core.on("rabbitmq.receive.post", handle_rabbitmq_receive)

from typing import Any
from typing import Optional

from ddtrace.internal import core
from ddtrace.internal import datastreams as _datastreams
from ddtrace.internal.datastreams.processor import DsmPathwayCodec
from ddtrace.internal.datastreams.utils import _calculate_byte_size
from ddtrace.internal.span_bus import find_span_on_context


def _payload_size(body: Any, headers: Optional[dict[str, Any]]) -> int:
    # No truth test on the body: some valid transport payloads raise on bool(). Unknown types count as 0 bytes.
    return _calculate_byte_size(body) + _calculate_byte_size(headers or {})


def handle_rabbitmq_publish(
    exchange: Optional[str], routing_key: Optional[str], headers: Optional[dict[str, Any]], body: Any, ctx: Any
) -> None:
    if (p := _datastreams.data_streams_processor()) is None:
        return

    # Shared by every AMQP client integration, so producers on one client link to consumers on another.
    # On the default (unnamed) exchange, the routing key is the destination queue name.
    if not exchange and routing_key:
        pathway_tags = ["direction:out", f"topic:{routing_key}", "type:rabbitmq"]
    else:
        pathway_tags = ["direction:out"]
        # An exchange of None carries no exchange tag; the empty name of the default exchange does.
        if exchange is not None:
            pathway_tags.append(f"exchange:{exchange}")
        pathway_tags.append(f"has_routing_key:{str(bool(routing_key)).lower()}")
        pathway_tags.append("type:rabbitmq")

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


# The integrations dispatch these events only while DSM is enabled. Subscribed unconditionally
# so remote config can enable DSM at runtime; each handler is a no-op while
# data_streams_processor() is None.
core.on("rabbitmq.publish.start", handle_rabbitmq_publish)
core.on("rabbitmq.receive.post", handle_rabbitmq_receive)

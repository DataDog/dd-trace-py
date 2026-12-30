from collections.abc import Mapping
from types import TracebackType
from typing import Any
from typing import Optional

from ddtrace._trace._span_link import SpanLinkKind as _SpanLinkKind
from ddtrace._trace._span_pointer import _SpanPointerDirection
from ddtrace._trace._span_pointer import _SpanPointerDirectionName
from ddtrace._trace.span import Span
from ddtrace._trace.subscribers._base import TracingSubscriber
from ddtrace._trace.websocket import WebSocketMessageEvent
from ddtrace.constants import _ORIGIN_KEY
from ddtrace.constants import SPAN_KIND
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanLinkKind
from ddtrace.ext import SpanTypes
from ddtrace.ext import net
from ddtrace.ext import websocket
from ddtrace.internal import core
from ddtrace.internal.compat import is_valid_ip
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.constants import SAMPLING_DECISION_TRACE_TAG_KEY
from ddtrace.internal.constants import SPAN_LINK_KIND
from ddtrace.internal.constants import W3C_TRACESTATE_KEY
from ddtrace.internal.logger import get_logger
from ddtrace.internal.sampling import _inherit_sampling_tags
from ddtrace.internal.span_bus import find_span_on_context
from ddtrace.internal.span_bus import span_from_context
from ddtrace.internal.utils.http import w3c_get_tracestate_list_member


log = get_logger(__name__)


def _set_message_tags(span: Span, message: Mapping[str, Any]) -> None:
    if "text" in message:
        span._set_attribute(websocket.MESSAGE_TYPE, "text")
        span._set_attribute(websocket.MESSAGE_LENGTH, len(message["text"].encode("utf-8")))
    elif "binary" in message:
        span._set_attribute(websocket.MESSAGE_TYPE, "binary")
        span._set_attribute(websocket.MESSAGE_LENGTH, len(message["bytes"]))


def _set_close_tags(span: Span, message: Mapping[str, Any]) -> None:
    code = message.get("code")
    reason = message.get("reason")
    if code is not None:
        span._set_attribute(websocket.CLOSE_CODE, code)
    if reason:
        span.set_tag(websocket.CLOSE_REASON, reason)


def _set_client_ip_tags(span: Span, scope: Mapping[str, Any]) -> None:
    client = scope["client"]
    if len(client) >= 1:
        client_ip = client[0]
        span._set_attribute(net.TARGET_HOST, client_ip)
        try:
            is_valid_ip(client_ip)
            span._set_attribute("network.client.ip", client_ip)
        except ValueError as e:
            log.debug("Could not validate client IP address for websocket send message: %s", str(e))


def _span_pointer_attributes(event: WebSocketMessageEvent, handshake_span: Span) -> dict[str, Any]:
    """Link attributes that identify the same message on the client's side of the connection.

    They are derived from the ids of the handshake span, so they only match if its context came from the client.
    """
    if (
        not event.integration_config.distributed_tracing
        or not handshake_span._parent_context
        or not handshake_span._parent_context._is_remote
    ):
        return {}

    counters = event.scope["datadog"]
    counter_name = "websocket_receive_counter" if event.is_incoming else "websocket_send_counter"
    counter = counters[counter_name] = counters.get(counter_name, 0) + 1

    # Format: <prefix><128 bit hex trace id><64 bit hex span id><32 bit hex counter>
    # Prefix: 'S' for server outgoing, 'C' for server incoming
    prefix = "C" if event.is_incoming else "S"
    if event.is_incoming:
        name, direction = _SpanPointerDirectionName.UPSTREAM, _SpanPointerDirection.UPSTREAM
    else:
        name, direction = _SpanPointerDirectionName.DOWNSTREAM, _SpanPointerDirection.DOWNSTREAM
    return {
        "link.name": name,
        "dd.kind": _SpanLinkKind.SPAN_POINTER.value,
        "ptr.kind": SpanTypes.WEBSOCKET,
        "ptr.dir": direction,
        "ptr.hash": f"{prefix}{handshake_span.trace_id:032x}{handshake_span.span_id:016x}{counter:08x}",
    }


def _copy_trace_level_tags(target_span: Span, parent: Span) -> None:
    """
    Copies baggage, tags, origin, sampling decision from parent span to target span.
    """
    for key, value in parent.context._baggage.items():
        target_span.context.set_baggage_item(key, value)
        target_span._set_attribute(f"baggage.{key}", value)

    if parent.context.sampling_priority is not None:
        target_span.context.sampling_priority = parent.context.sampling_priority

    # Materialize a deferred local decision before detaching it from the parent trace.
    _ = parent.context._tracestate
    raw_tracestate = parent.context._meta.get(W3C_TRACESTATE_KEY, "")
    ot_value = w3c_get_tracestate_list_member(raw_tracestate, "ot")
    if ot_value is not None:
        # WebSocket message spans start independent traces. Copy only canonical ot=
        # sampling data; other vendor members describe the parent trace.
        target_span.context._meta[W3C_TRACESTATE_KEY] = "ot=" + ot_value

    if parent.context._meta.get(_ORIGIN_KEY):
        target_span._set_attribute(_ORIGIN_KEY, parent.context._meta[_ORIGIN_KEY])

    if parent.context._meta.get(SAMPLING_DECISION_TRACE_TAG_KEY):
        target_span._set_attribute(
            SAMPLING_DECISION_TRACE_TAG_KEY, parent.context._meta[SAMPLING_DECISION_TRACE_TAG_KEY]
        )


class WebSocketMessageSubscriber(TracingSubscriber[WebSocketMessageEvent]):
    event_names = (WebSocketMessageEvent.event_name,)

    @classmethod
    def _on_context_started(cls, ctx: core.ExecutionContext[WebSocketMessageEvent]) -> None:
        request_span = find_span_on_context(ctx.event.request_context)
        if request_span is not None:
            ctx.event.service = request_span.service
        super()._on_context_started(ctx)

    @classmethod
    def _on_context_ended(
        cls,
        ctx: core.ExecutionContext[WebSocketMessageEvent],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        if exc_info[1] is not None and not isinstance(exc_info[1], Exception):
            # Servers cancel a pending receive when they shut down or the request ends. That is not an error.
            exc_info = (None, None, None)
        super()._on_context_ended(ctx, exc_info)

    @classmethod
    def on_ended(
        cls,
        ctx: core.ExecutionContext[WebSocketMessageEvent],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        event = ctx.event
        message = event.message
        if message is None:
            return
        span = span_from_context(ctx)
        span._set_attribute(COMPONENT, event.integration_config.integration_name)
        span._set_attribute(SPAN_KIND, SpanKind.CONSUMER if event.is_incoming else SpanKind.PRODUCER)

        if not event.is_incoming:
            _set_client_ip_tags(span, event.scope)
        elif not event.is_close:
            span._set_attribute(websocket.RECEIVE_DURATION_TYPE, "blocking")
        if event.is_close:
            _set_close_tags(span, message)
        else:
            _set_message_tags(span, message)
            span._set_attribute(websocket.MESSAGE_FRAMES, 1)

        if ctx.parent is None:
            return
        # The handshake, or the receive operation that returned the client's close message.
        linked_span = span_from_context(ctx.parent)
        link_attributes = {SPAN_LINK_KIND: SpanLinkKind.EXECUTED if event.is_incoming else SpanLinkKind.RESUMING}
        link_attributes.update(_span_pointer_attributes(event, linked_span))
        span.link_span(linked_span.context, link_attributes)

        if event.is_incoming and getattr(event.integration_config, "asgi_websocket_messages_inherit_sampling", True):
            _inherit_sampling_tags(span, linked_span._local_root)
        if event.is_incoming or event.is_close:
            _copy_trace_level_tags(span, linked_span)

import re
from types import TracebackType
from typing import Any
from typing import Optional

from ddtrace._trace.context import Context
from ddtrace._trace.subscribers.messaging import MessagingConsumeSubscriber
from ddtrace._trace.subscribers.messaging import MessagingProduceSubscriber
from ddtrace.contrib._events.rabbitmq import RabbitMQConsumeEvent
from ddtrace.contrib._events.rabbitmq import RabbitMQEvent
from ddtrace.contrib._events.rabbitmq import RabbitMQProducerEvent
from ddtrace.ext import net
from ddtrace.ext import rabbitmq as rabbitmqx
from ddtrace.internal import core
from ddtrace.internal.core.events.update import ContextUpdateEvent
from ddtrace.internal.span_bus import find_span_on_context
from ddtrace.propagation.http import HTTPPropagator
from ddtrace.trace import tracer


# RabbitMQ server-named queues (amq.gen-*, direct reply-to) and aio-pika RobustQueue
# client-generated anonymous queues: 9.0.0 uses amq_0x<hex>, 9.6.2+ / 10.x uses amq_<uuid4().hex>.
_ROBUST_ANON_QUEUE_RE = re.compile(r"^amq_(?:0x[0-9a-f]{1,32}|[0-9a-f]{32})$")


def _safe_resource(destination: Optional[str]) -> Optional[str]:
    if (
        not destination
        or destination.startswith(("amq.gen-", "amq.rabbitmq.reply-to"))
        or _ROBUST_ANON_QUEUE_RE.match(destination)
    ):
        return None
    return destination


def _populate_common_tags(event: RabbitMQEvent) -> None:
    event.messaging_system = rabbitmqx.PROVIDER
    tags = event.tags
    if event.exchange is not None:
        tags[rabbitmqx.EXCHANGE] = event.exchange
    if event.routing_key is not None:
        tags[rabbitmqx.ROUTING_KEY] = event.routing_key
    if event.queue:
        tags[rabbitmqx.QUEUE] = event.queue
    if event.host:
        tags[net.TARGET_HOST] = event.host
    if event.vhost:
        tags[rabbitmqx.VHOST] = event.vhost


def _set_tags_again(ctx: core.ExecutionContext[Any]) -> None:
    """Report the tags at the end too, so that they replace values that user code set."""
    core.dispatch_event(ContextUpdateEvent(context=ctx, tags={**ctx.event.tags}))


class RabbitMQProduceSubscriber(MessagingProduceSubscriber):
    event_names = (RabbitMQProducerEvent.event_name,)

    @classmethod
    def _on_context_started(cls, ctx: core.ExecutionContext[Any]) -> None:
        event: RabbitMQProducerEvent = ctx.event
        # Populate resource and tags before MessagingProduceSubscriber.on_started injects headers and triggers sampling.
        event.resource = _safe_resource(event.destination)
        _populate_common_tags(event)
        super()._on_context_started(ctx)

    @classmethod
    def on_started(cls, ctx: core.ExecutionContext[Any]) -> None:
        event: RabbitMQProducerEvent = ctx.event
        if event.port is not None:
            span = find_span_on_context(ctx)
            if span is not None:
                span._set_attribute(net.TARGET_PORT, event.port)

    @classmethod
    def on_ended(
        cls,
        ctx: core.ExecutionContext[Any],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        _set_tags_again(ctx)


class RabbitMQConsumeSubscriber(MessagingConsumeSubscriber):
    event_names = (RabbitMQConsumeEvent.event_name,)

    @staticmethod
    def _extract_context(headers: dict[str, Any]) -> Context:
        return HTTPPropagator.extract(  # type: ignore[no-untyped-call, no-any-return]
            {
                str(k): v.decode("utf-8", errors="ignore") if isinstance(v, (bytes, bytearray)) else str(v)
                for k, v in headers.items()
                if v is not None
            }
        )

    @classmethod
    def _on_context_started(cls, ctx: core.ExecutionContext[Any]) -> None:
        event: RabbitMQConsumeEvent = ctx.event
        event.resource = _safe_resource(event.destination)
        _populate_common_tags(event)
        if event.redelivered is not None:
            event.tags[rabbitmqx.REDELIVERED] = str(event.redelivered).lower()
        if (
            event.integration_config is not None
            and event.integration_config.distributed_tracing_enabled
            and event.message_headers
        ):
            if event.propagation_as_span_links:
                ctx.set_item("upstream_context", cls._extract_context(event.message_headers))
            else:
                parent = cls._extract_context(event.message_headers)
                has_ids = bool(parent.trace_id and parent.span_id)
                has_restart_links = bool(parent._span_links)
                # Baggage-only messages keep ambient local parenting if a local span is active.
                has_baggage_only = bool(parent.get_all_baggage_items()) and tracer.context_provider.active() is None
                if has_ids or has_restart_links or has_baggage_only:
                    event.distributed_context = parent
                    event.use_active_context = False
        if event.activate and event.distributed_context is not None:
            ctx.set_item("previous_active_context", tracer.context_provider.active())
        super()._on_context_started(ctx)

    @classmethod
    def on_started(cls, ctx: core.ExecutionContext[Any]) -> None:
        event: RabbitMQConsumeEvent = ctx.event
        span = find_span_on_context(ctx)
        if span is None:
            return
        if event.port is not None:
            span._set_attribute(net.TARGET_PORT, event.port)

    @classmethod
    def on_ended(
        cls,
        ctx: core.ExecutionContext[Any],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        _set_tags_again(ctx)
        upstream = ctx.get_item("upstream_context")
        if upstream is not None:
            cls._link_upstream(ctx, [upstream])

    @classmethod
    def _on_context_ended(
        cls,
        ctx: core.ExecutionContext[Any],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        event: RabbitMQConsumeEvent = ctx.event
        try:
            super()._on_context_ended(ctx, exc_info)
        finally:
            if event.activate and event.distributed_context is not None:
                tracer.context_provider.activate(ctx.get_item("previous_active_context"))

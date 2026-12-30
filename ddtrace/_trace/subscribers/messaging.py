from types import TracebackType
from typing import Any
from typing import Optional
from typing import cast

from ddtrace._trace.context import Context
from ddtrace._trace.messaging import MessagingEvent
from ddtrace._trace.subscribers._base import TracingSubscriber
from ddtrace.contrib import trace_utils
from ddtrace.contrib._events.messaging import MessagingConsumeEvent
from ddtrace.contrib._events.messaging import MessagingProducerEvent
from ddtrace.ext import net
from ddtrace.internal import core
from ddtrace.internal.constants import MESSAGING_BATCH_COUNT
from ddtrace.internal.constants import MESSAGING_DESTINATION_NAME
from ddtrace.internal.constants import MESSAGING_MESSAGE_ID
from ddtrace.internal.constants import MESSAGING_OPERATION
from ddtrace.internal.constants import MESSAGING_SYSTEM
from ddtrace.internal.span_bus import span_from_context
from ddtrace.propagation.http import HTTPPropagator
from ddtrace.trace import tracer


def _populate_messaging_tags(event: MessagingEvent) -> None:
    tags = event.tags
    if event.messaging_system is not None:
        tags[MESSAGING_SYSTEM] = event.messaging_system
    if event.destination is not None:
        tags[MESSAGING_DESTINATION_NAME] = event.destination
    if event.messaging_op is not None:
        tags[MESSAGING_OPERATION] = event.messaging_op
    if event.message_id is not None:
        tags[MESSAGING_MESSAGE_ID] = event.message_id
    if event.batch_count is not None:
        tags[MESSAGING_BATCH_COUNT] = event.batch_count
    if event.target_name is not None:
        tags[net.TARGET_NAME] = event.target_name


def link_message_carriers(ctx: core.ExecutionContext[Any]) -> None:
    """Link the span to every message carrier of the event that holds a trace and span id."""
    event: MessagingEvent = ctx.event
    if event.link_carriers and trace_utils.distributed_tracing_enabled(event.integration_config):
        span = span_from_context(ctx)
        for carrier in event.link_carriers:
            parent_context = HTTPPropagator.extract(carrier)  # type: ignore[no-untyped-call]
            if parent_context.trace_id is not None and parent_context.span_id is not None:
                span.link_span(parent_context)


class MessagingSubscriber(TracingSubscriber[Any]):
    """Tags the message data that producers and consumers share, at the start and again for what is learned later."""

    @classmethod
    def _prepare_span(cls, ctx: core.ExecutionContext[Any]) -> None:
        # Tags must be on the span before on_started injects headers, which triggers sampling.
        _populate_messaging_tags(ctx.event)
        super()._prepare_span(ctx)

    @classmethod
    def _on_context_ended(
        cls,
        ctx: core.ExecutionContext[Any],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        event: MessagingEvent = ctx.event
        _populate_messaging_tags(event)
        if event.overwrite_user_tags:
            # As if all tags were learned after the start.
            event._start_tags = {}
        super()._on_context_ended(ctx, exc_info)


class MessagingProduceSubscriber(MessagingSubscriber):
    event_names = (MessagingProducerEvent.event_name,)

    @classmethod
    def on_started(cls, ctx: core.ExecutionContext[Any]) -> None:
        event: MessagingProducerEvent = ctx.event

        if (
            event.distributed_headers is not None or event.inject_headers is not None
        ) and trace_utils.distributed_tracing_enabled(event.integration_config):
            context = span_from_context(ctx).context
            if event.inject_headers is None:
                HTTPPropagator.inject(context, cast(dict[str, str], event.distributed_headers))
            else:
                # distributed_headers can also hold headers of the message, which inject_headers must not copy.
                headers: dict[str, str] = {}
                HTTPPropagator.inject(context, headers)
                if event.distributed_headers is not None:
                    event.distributed_headers.update(headers)
                event.inject_headers(headers)
        link_message_carriers(ctx)

    @classmethod
    def on_ended(
        cls,
        ctx: core.ExecutionContext[Any],
        _exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        event: MessagingProducerEvent = ctx.event
        span = span_from_context(ctx)
        for link_ctx in event.span_links:
            if link_ctx.trace_id and link_ctx.span_id:
                span.link_span(link_ctx)


class MessagingConsumeSubscriber(MessagingSubscriber):
    event_names = (MessagingConsumeEvent.event_name,)

    @staticmethod
    def _extract_context(headers: dict[str, Any]) -> Context:
        # HTTPPropagator.extract has no return annotation in the legacy propagation API.
        return HTTPPropagator.extract(  # type: ignore[no-untyped-call, no-any-return]
            {
                str(key): value.decode("utf-8", errors="ignore")
                if isinstance(value, (bytes, bytearray))
                else str(value)
                for key, value in headers.items()
                if value is not None
            }
        )

    @staticmethod
    def _propagates(event: MessagingConsumeEvent) -> bool:
        return bool(event.message_headers) and event.integration_config.distributed_tracing_enabled

    @classmethod
    def _prepare_span(cls, ctx: core.ExecutionContext[Any]) -> None:
        event: MessagingConsumeEvent = ctx.event
        if cls._propagates(event) and not event.propagation_as_span_links:
            parent = cls._extract_context(event.message_headers[0])
            if (parent.trace_id and parent.span_id) or (
                event.use_context_without_ids
                and (
                    parent._span_links
                    # Baggage alone does not replace a local parent.
                    or (parent.get_all_baggage_items() and tracer.context_provider.active() is None)
                )
            ):
                event.parent = parent
                if event.activate:
                    ctx.set_item("displaced_context", (tracer.context_provider.active(),))
        super()._prepare_span(ctx)

    @classmethod
    def _on_context_ended(
        cls,
        ctx: core.ExecutionContext[Any],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        event: MessagingConsumeEvent = ctx.event
        if event.propagation_as_span_links and cls._propagates(event):
            event.span_links.extend(cls._extract_context(headers) for headers in event.message_headers)
        try:
            super()._on_context_ended(ctx, exc_info)
        finally:
            # A remote parent cannot restore the local span displaced by activation.
            displaced = ctx.get_item("displaced_context")
            if displaced is not None:
                tracer.context_provider.activate(displaced[0])
            if event.flush_on_end:
                tracer.flush()  # type: ignore[no-untyped-call]

    @classmethod
    def on_ended(
        cls,
        ctx: core.ExecutionContext[Any],
        _exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        event: MessagingConsumeEvent = ctx.event
        span = span_from_context(ctx)
        for link_ctx in event.span_links:
            if link_ctx.trace_id and link_ctx.span_id:
                span.link_span(link_ctx)
            for extracted_link in link_ctx._span_links:
                span.set_link(
                    trace_id=extracted_link.trace_id,
                    span_id=extracted_link.span_id,
                    tracestate=extracted_link.tracestate,
                    flags=extracted_link.flags,
                    attributes=extracted_link.attributes,
                )

from types import TracebackType
from typing import Any
from typing import Optional
from typing import Union
from typing import cast

from ddtrace._trace.subscribers._base import TracingSubscriber
from ddtrace.contrib import trace_utils
from ddtrace.contrib._events.messaging import MessagingConsumeEvent
from ddtrace.contrib._events.messaging import MessagingProducerEvent
from ddtrace.internal import core
from ddtrace.internal.constants import MESSAGING_BATCH_COUNT
from ddtrace.internal.constants import MESSAGING_DESTINATION_NAME
from ddtrace.internal.constants import MESSAGING_MESSAGE_ID
from ddtrace.internal.constants import MESSAGING_OPERATION
from ddtrace.internal.constants import MESSAGING_SYSTEM
from ddtrace.internal.span_bus import span_from_context
from ddtrace.propagation.http import HTTPPropagator


def _populate_messaging_tags(event: Union[MessagingProducerEvent, MessagingConsumeEvent]) -> None:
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


class MessagingProduceSubscriber(TracingSubscriber[MessagingProducerEvent]):
    event_names = (MessagingProducerEvent.event_name,)

    @classmethod
    def _prepare_span(cls, ctx: core.ExecutionContext[Any]) -> None:
        # Tags must be on the span before on_started injects headers, which triggers sampling.
        _populate_messaging_tags(ctx.event)
        super()._prepare_span(ctx)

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

    @classmethod
    def on_ended(
        cls,
        ctx: core.ExecutionContext[Any],
        _exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        event: MessagingProducerEvent = ctx.event
        _populate_messaging_tags(event)
        span = span_from_context(ctx)
        for key, value in event.tags.items():
            span._set_attribute(key, value)

        for link_ctx in event.span_links:
            if link_ctx.trace_id and link_ctx.span_id:
                span.link_span(link_ctx)


class MessagingConsumeSubscriber(TracingSubscriber[MessagingConsumeEvent]):
    event_names = (MessagingConsumeEvent.event_name,)

    @classmethod
    def _prepare_span(cls, ctx: core.ExecutionContext[Any]) -> None:
        _populate_messaging_tags(ctx.event)
        super()._prepare_span(ctx)

    @classmethod
    def on_ended(
        cls,
        ctx: core.ExecutionContext[Any],
        _exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        event: MessagingConsumeEvent = ctx.event
        _populate_messaging_tags(event)
        span = span_from_context(ctx)
        for key, value in event.tags.items():
            span._set_attribute(key, value)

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

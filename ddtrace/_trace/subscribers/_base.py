from collections.abc import Sequence
from types import TracebackType
from typing import Any
from typing import ClassVar
from typing import Generic
from typing import Optional
from typing import TypeVar

from ddtrace import config
from ddtrace._trace.events import ServiceMode
from ddtrace._trace.events import TracingEvent
from ddtrace._trace.events import TracingEvents
from ddtrace._trace.propagation import activate_distributed_headers
from ddtrace._trace.span import Span
from ddtrace.constants import _SPAN_MEASURED_KEY
from ddtrace.constants import SPAN_KIND
from ddtrace.internal import core
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.core.events.exception import ContextExceptionEvent
from ddtrace.internal.core.span_lifecycle import SpanContextSnapshot
from ddtrace.internal.core.span_lifecycle import SpanContextTagExclusion
from ddtrace.internal.core.span_lifecycle import SpanLifecycleEvents
from ddtrace.internal.core.subscriber import ContextSubscriber
from ddtrace.internal.core.subscriber import Subscriber
from ddtrace.internal.logger import get_logger
from ddtrace.internal.span_bus import find_span_on_context
from ddtrace.internal.span_bus import span_from_context
from ddtrace.internal.span_bus import store_span_on_context
from ddtrace.internal.utils.service import set_service_and_source
from ddtrace.trace import tracer


log = get_logger(__name__)

TracingEventType = TypeVar("TracingEventType", bound=TracingEvent)


def _is_error(event: TracingEvent, exc: BaseException) -> bool:
    """Ask event.is_error. If it fails, the exception is an error, and the span still finishes."""
    try:
        return event.is_error is None or event.is_error(exc)
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException:
        # Not only Exception: reading a cancelled future raises asyncio.CancelledError.
        log.debug("is_error failed for %r", type(exc), exc_info=True)
        return True


def _finish_span(
    ctx: core.ExecutionContext[TracingEventType],
    exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
) -> None:
    """Finish the span in the context.

    If no span is present, do nothing.
    Reimplementing finish span here prevents circular import with trace_handlers.
    Once every integration adopts the events API, trace_handlers._finish_span
    should be completely removed.
    """
    span = span_from_context(ctx)
    if not span:
        return

    event = ctx.event
    if event.resolve_service_on_end and event.service_mode is ServiceMode.RESOLVE:
        set_service_and_source(
            span,
            ctx.get_item("service", event.service),
            event.integration_config or dict(),
            default_service_key=event.default_service_key,
        )

    exc_type, exc_value, exc_traceback = exc_info
    if exc_type and exc_value and exc_traceback and _is_error(event, exc_value):
        span.set_exc_info(exc_type, exc_value, exc_traceback)
    elif ctx.get_item("should_set_traceback", False):
        span.set_traceback()
    span.finish(finish_time=event.finish_time)


def _start_span(ctx: core.ExecutionContext[TracingEventType]) -> Span:
    """Adaptation of _start_span from trace_handlers to use the event directly
    Once every integration adopted events API, trace_handlers _start_span
    should be completely removed.

    Args:
        ctx: ExecutionContext containing the event
    Returns:
        The created Span
    """
    event = ctx.event

    integration_config = event.integration_config
    if integration_config and event.activate_distributed_headers:
        activate_distributed_headers(
            tracer,
            int_config=integration_config,
            request_headers=getattr(event, "distributed_request_headers", None)
            or getattr(event, "request_headers", None),
            override=getattr(event, "distributed_headers_config_override", None),
        )

    span_kwargs: dict[str, Any] = {
        "span_type": event.span_type,
        "resource": event.resource,
        "service": None if event.service_mode is ServiceMode.RESOLVE_AFTER_START else event.service,
        "activate": event.activate,
    }

    if config._inferred_proxy_services_enabled:
        # TODO(IDM): Subscriber should be added for Inferred Proxy span handling
        # dispatch event for checking headers and possibly making an inferred proxy span
        core.dispatch("inferred_proxy.start", (ctx, span_kwargs, event.use_active_context))
        # re-get span_kwargs in case an inferred span was created and we have a new span_kwargs.child_of field
        span_kwargs = ctx.get_item("span_kwargs", span_kwargs)

    default_child_of = tracer.context_provider.active() if event.use_active_context else event.distributed_context
    if default_child_of is not None:
        span_kwargs.setdefault("child_of", default_child_of)

    span = tracer.start_span(event.operation_name, **span_kwargs)
    if event.start_ns is not None:
        span.start_ns = event.start_ns
    if event.component is not None:
        span._set_attribute(COMPONENT, event.component)
    if event.span_kind:
        span._set_attribute(SPAN_KIND, event.span_kind)
    for _k, _v in event.tags.items():
        span._set_attribute(_k, _v)

    if event.measured:
        span._set_attribute(_SPAN_MEASURED_KEY, 1)

    if event.service_mode is not ServiceMode.KEEP:
        set_service_and_source(
            span,
            event.service or ctx.get_item("service") or "",
            integration_config or dict(),
            default_service_key=event.default_service_key,
        )
    store_span_on_context(ctx, span)

    if config._inferred_proxy_services_enabled:
        # TODO(IDM): Subscriber should be added for Inferred Proxy span handling
        # dispatch event for inferred proxy finish
        core.dispatch("inferred_proxy.finish", (ctx,))

    return span


# PERF: every span with an event looks these up, so avoid the enum access.
_SPAN_STARTING = SpanLifecycleEvents.SPAN_STARTING.value + "."
_SPAN_STARTED = SpanLifecycleEvents.SPAN_STARTED.value + "."
_SPAN_FINISHING = SpanLifecycleEvents.SPAN_FINISHING.value + "."


def _dispatch_lifecycle(phase: str, ctx: core.ExecutionContext[TracingEventType]) -> None:
    event_name = phase + ctx.identifier
    if core.has_listeners(event_name):
        core.dispatch(event_name, (ctx,))


class TracingSubscriber(ContextSubscriber[TracingEventType], Generic[TracingEventType]):
    """Subscriber that automatically manages span lifecycle for SpanContextEvent.

    This base class handles span creation and finishing, so subclasses only need to
    override on_started/on_ended for their specific logic.

    It also dispatches span lifecycle events with (ctx,), suffixed with the context identifier, so other products
    can take part in the span:
    - span.starting.<identifier>: before the span is created, the event can still be changed
    - span.started.<identifier>: after the span is created and on_started handlers ran
    - span.finishing.<identifier>: before on_ended handlers run and the span is finished

    Example:
        class MySpanSubscriber(TracingSubscriber):
            event_names = ("my.span",)

            @classmethod
            def on_started(cls, ctx):
                span_from_context(ctx).set_tag("custom.tag", "value")

            @classmethod
            def on_ended(cls, ctx, exc_info):
                if exc_info[1]:
                    span_from_context(ctx).set_tag("error", True)

        MySpanSubscriber.register()
    """

    # Register here events that just create / finish spans
    event_names: ClassVar[Sequence[str]] = (TracingEvents.SPAN_LIFECYCLE.value,)

    @classmethod
    def _prepare_span(cls, ctx: core.ExecutionContext[TracingEventType]) -> None:
        """Override to derive the tags, the resource or the parent of the span from the other fields of the event."""

    @classmethod
    def _on_context_started(cls, ctx: core.ExecutionContext[TracingEventType]) -> None:
        _dispatch_lifecycle(_SPAN_STARTING, ctx)
        cls._prepare_span(ctx)
        _start_span(ctx)
        for handler in cls._started_handlers:
            handler(ctx)
        _dispatch_lifecycle(_SPAN_STARTED, ctx)

    @classmethod
    def _on_context_ended(
        cls,
        ctx: core.ExecutionContext[TracingEventType],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        try:
            try:
                _dispatch_lifecycle(_SPAN_FINISHING, ctx)
            finally:
                for handler in cls._ended_handlers:
                    handler(ctx, exc_info)
        finally:
            if getattr(ctx.event, "_end_span", True):
                _finish_span(ctx, exc_info)


class SpanExceptionSubscriber(Subscriber):
    event_names = (ContextExceptionEvent.event_name,)

    @classmethod
    def on_event(cls, event: ContextExceptionEvent) -> None:
        span = find_span_on_context(event.context)
        exc_type, exc_value, traceback = event.exc_info
        if span is not None and exc_type is not None and exc_value is not None and traceback is not None:
            span.set_exc_info(exc_type, exc_value, traceback)


class SpanContextTagExclusionSubscriber(Subscriber):
    event_names = (SpanContextTagExclusion.event_name,)

    @classmethod
    def on_event(cls, event_instance: SpanContextTagExclusion) -> None:
        event_instance.span._exclude_context_tags(event_instance.prefixes)


class SpanContextSnapshotSubscriber(Subscriber):
    event_names = (SpanContextSnapshot.event_name,)

    @classmethod
    def on_event(cls, event_instance: SpanContextSnapshot) -> None:
        span = event_instance.span
        context = span.context.copy(span.trace_id, span.span_id)
        context._baggage = dict(context.get_all_baggage_items())
        # Keep shared sampling state while detaching metadata and baggage.
        context._meta = {
            key: value
            for key, value in context._meta.copy().items()
            if not (isinstance(key, str) and key.startswith(event_instance.excluded_tag_prefixes))
        }
        event_instance.snapshot = context

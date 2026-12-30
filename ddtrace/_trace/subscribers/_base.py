from collections.abc import Sequence
from types import TracebackType
from typing import Any
from typing import ClassVar
from typing import Generic
from typing import Optional
from typing import TypeVar
from typing import Union

from ddtrace import config
from ddtrace._trace.context import Context
from ddtrace._trace.events import ServiceMode
from ddtrace._trace.events import TracingEvent
from ddtrace._trace.events import TracingEvents
from ddtrace._trace.http_tags import set_instrumentation_resource
from ddtrace._trace.propagation import activate_distributed_headers
from ddtrace._trace.span import Span
from ddtrace.constants import _SPAN_MEASURED_KEY
from ddtrace.constants import SPAN_KIND
from ddtrace.internal import core
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.core.events.exception import ContextExceptionEvent
from ddtrace.internal.core.events.update import ContextUpdateEvent
from ddtrace.internal.core.span_lifecycle import SpanContextSnapshot
from ddtrace.internal.core.span_lifecycle import SpanContextTagExclusion
from ddtrace.internal.core.span_lifecycle import SpanLifecycleEvents
from ddtrace.internal.core.subscriber import ContextSubscriber
from ddtrace.internal.core.subscriber import Subscriber
from ddtrace.internal.span_bus import find_span_on_context
from ddtrace.internal.span_bus import span_from_context
from ddtrace.internal.span_bus import store_span_on_context
from ddtrace.internal.utils.service import set_service_and_source
from ddtrace.trace import tracer


TracingEventType = TypeVar("TracingEventType", bound=TracingEvent)

# PERF: shared by every event that starts without tags. Do not change it.
_NO_TAGS: dict[str, str] = {}


def _set_changes_since_start(ctx: core.ExecutionContext[TracingEventType]) -> None:
    """Report what the integration learned after the start, without touching tags that only user code changed."""
    event = ctx.event
    start_tags = event._start_tags
    if event.tags == start_tags and event.resource == event._start_resource:
        return
    # Without start tags the span was not started by _start_span.
    span = find_span_on_context(ctx)
    if span is None or start_tags is None:
        return
    for key, value in event.tags.items():
        if key not in start_tags or start_tags[key] != value:
            span._set_attribute(key, value)
    if event.resource and event.resource != event._start_resource:
        set_instrumentation_resource(span, event.resource)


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
    if (
        event.resolve_service_on_end
        and event.service_mode is ServiceMode.RESOLVE
        and event.integration_config is not None
    ):
        set_service_and_source(span, ctx.get_item("service", event.service), event.integration_config)

    exc_type, exc_value, exc_traceback = exc_info
    if exc_type and exc_value and exc_traceback:
        span.set_exc_info(exc_type, exc_value, exc_traceback)
    elif ctx.get_item("should_set_traceback", False):
        span.set_traceback()
    span.finish()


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

    # Without a config nothing sets the service after the start.
    inherit_service = event.service_mode is ServiceMode.RESOLVE_AFTER_START and integration_config is not None
    span_kwargs: dict[str, Any] = {
        "span_type": event.span_type,
        "resource": event.resource,
        "service": None if inherit_service else event.service,
        "activate": event.activate,
    }

    if config._inferred_proxy_services_enabled:
        # TODO(IDM): Subscriber should be added for Inferred Proxy span handling
        # dispatch event for checking headers and possibly making an inferred proxy span
        core.dispatch("inferred_proxy.start", (ctx, span_kwargs, event.use_active_context))
        # re-get span_kwargs in case an inferred span was created and we have a new span_kwargs.child_of field
        span_kwargs = ctx.get_item("span_kwargs", span_kwargs)

    default_child_of: Optional[Union[Span, Context]]
    if event.parent is not None:
        parent = event.parent
        default_child_of = find_span_on_context(parent) if isinstance(parent, core.ExecutionContext) else parent
    elif event.use_active_context:
        default_child_of = tracer.context_provider.active()
    else:
        default_child_of = event.distributed_context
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

    for ignored_exception in event.ignored_exceptions:
        span._ignore_exception(ignored_exception)

    event._start_tags = event.tags.copy() if event.tags else _NO_TAGS
    event._start_resource = event.resource

    if event.measured:
        span._set_attribute(_SPAN_MEASURED_KEY, 1)

    if event.service_mode is not ServiceMode.KEEP and integration_config is not None:
        set_service_and_source(span, event.service or ctx.get_item("service") or "", integration_config)
    store_span_on_context(ctx, span)

    if config._inferred_proxy_services_enabled:
        # TODO(IDM): Subscriber should be added for Inferred Proxy span handling
        # dispatch event for inferred proxy finish
        core.dispatch("inferred_proxy.finish", (ctx,))

    return span


class TracingSubscriber(ContextSubscriber[TracingEventType], Generic[TracingEventType]):
    """Subscriber that automatically manages span lifecycle for SpanContextEvent.

    This base class handles span creation and finishing, so subclasses only need to
    override on_started/on_ended for their specific logic.

    Integrations can change event.tags and event.resource until the context ends. The changes are on the span when
    on_ended handlers run.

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
    def _on_context_started(cls, ctx: core.ExecutionContext[TracingEventType]) -> None:
        try:
            _start_span(ctx)
            for handler in cls._started_handlers:
                handler(ctx)
        except Exception:
            # The operation goes on, and its span ends with it.
            raise
        except BaseException as e:
            # The with block is not entered, so nothing else ends the span.
            if find_span_on_context(ctx) is not None:
                cls._on_context_ended(ctx, (type(e), e, e.__traceback__))
            raise

    @classmethod
    def _on_context_ended(
        cls,
        ctx: core.ExecutionContext[TracingEventType],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        try:
            _set_changes_since_start(ctx)
            for handler in cls._ended_handlers:
                handler(ctx, exc_info)
        finally:
            if getattr(ctx.event, "_end_span", True):
                _finish_span(ctx, exc_info)


def update_span(event: ContextUpdateEvent) -> Optional[Span]:
    """Report the data of the event on its span, and return the span."""
    span = tracer.current_span() if event.context is None else find_span_on_context(event.context)
    if span is None:
        return None
    if event.resource is not None:
        set_instrumentation_resource(span, event.resource)
    for key, value in event.tags.items():
        span._set_attribute(key, value)
    return span


class ContextUpdateSubscriber(Subscriber):
    event_names: Sequence[str] = (ContextUpdateEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: ContextUpdateEvent) -> None:
        update_span(event_instance)


class SpanLifecycleSubscriber(TracingSubscriber[TracingEventType], Generic[TracingEventType]):
    """TracingSubscriber that dispatches span lifecycle events with (ctx,), suffixed with the context
    identifier, so other products can take part in the span it owns:
    - span.starting.<identifier>: before the span is created, the event can still be changed
    - span.started.<identifier>: after the span is created and on_started handlers ran
    - span.finishing.<identifier>: before on_ended handlers run and the span is finished
    """

    @classmethod
    def _on_context_started(cls, ctx: core.ExecutionContext[TracingEventType]) -> None:
        core.dispatch(f"{SpanLifecycleEvents.SPAN_STARTING.value}.{ctx.identifier}", (ctx,))
        super()._on_context_started(ctx)
        core.dispatch(f"{SpanLifecycleEvents.SPAN_STARTED.value}.{ctx.identifier}", (ctx,))

    @classmethod
    def _on_context_ended(
        cls,
        ctx: core.ExecutionContext[TracingEventType],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        try:
            core.dispatch(f"{SpanLifecycleEvents.SPAN_FINISHING.value}.{ctx.identifier}", (ctx,))
        finally:
            super()._on_context_ended(ctx, exc_info)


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

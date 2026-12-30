from collections.abc import Sequence
from types import TracebackType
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
from ddtrace.constants import ERROR_MSG
from ddtrace.constants import ERROR_TYPE
from ddtrace.constants import SPAN_KIND
from ddtrace.constants import USER_KEEP
from ddtrace.internal import core
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.core.events.exception import ContextExceptionEvent
from ddtrace.internal.core.events.update import ContextUpdateEvent
from ddtrace.internal.core.events.update import OperationError
from ddtrace.internal.core.span_lifecycle import SpanContextSnapshot
from ddtrace.internal.core.span_lifecycle import SpanContextTagExclusion
from ddtrace.internal.core.span_lifecycle import SpanLifecycleEvents
from ddtrace.internal.core.subscriber import ContextSubscriber
from ddtrace.internal.core.subscriber import Subscriber
from ddtrace.internal.logger import get_logger
from ddtrace.internal.span_bus import find_span_on_context
from ddtrace.internal.span_bus import span_from_context
from ddtrace.internal.span_bus import store_span_on_context
from ddtrace.internal.utils.formats import format_exception_type
from ddtrace.internal.utils.service import set_service_and_source
from ddtrace.trace import tracer


log = get_logger(__name__)

TracingEventType = TypeVar("TracingEventType", bound=TracingEvent)

# PERF: shared by every event that starts without tags. Do not change it.
_NO_TAGS: dict[str, str] = {}


def _set_error(span: Span, error: Union[BaseException, OperationError]) -> None:
    if isinstance(error, BaseException):
        if error.__traceback__ is not None:
            span.set_exc_info(type(error), error, error.__traceback__)
            return
        # An error that was never raised, which set_exc_info skips. It also skips these two.
        if isinstance(error, tuple(span._ignored_exceptions or ())) or (
            isinstance(error, SystemExit) and error.code == 0
        ):
            return
        try:
            message = str(error)
        except Exception:
            message = type(error).__name__
        error = OperationError(format_exception_type(type(error)), message)
    span.error = 1
    if error.type is not None:
        span._set_attribute(ERROR_TYPE, error.type)
    if error.message is not None:
        span._set_attribute(ERROR_MSG, error.message)


def _set_changes_since_start(ctx: core.ExecutionContext[TracingEventType]) -> None:
    """Report what the integration learned after the start, without touching tags that only user code changed."""
    event = ctx.event
    start_tags = event._start_tags
    # Without start tags the span was not started by _start_span.
    span = find_span_on_context(ctx)
    if span is None or start_tags is None:
        return
    for key, value in event.tags.items():
        if key not in start_tags or start_tags[key] != value:
            span._set_attribute(key, value)
    if event.resource and event.resource != event._start_resource:
        set_instrumentation_resource(span, event.resource)


def _is_error(event: Optional[TracingEvent], exc: BaseException) -> bool:
    """Ask event.is_error. If it fails, the exception is an error, and the span still finishes."""
    is_error = getattr(event, "is_error", None)
    try:
        return is_error is None or is_error(exc)
    except Exception:
        log.debug("is_error failed for %r", type(exc), exc_info=True)
        return True


def _finish_span(
    ctx: core.ExecutionContext[TracingEventType],
    exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
) -> None:
    """Finish the span in the context.

    Reimplementing finish span here prevents circular import with trace_handlers.
    Once every integration adopts the events API, trace_handlers._finish_span
    should be completely removed.
    """
    span = span_from_context(ctx)
    event = ctx.event
    if event.service_mode is ServiceMode.RESOLVE and event.integration_config is not None:
        service = ctx.get_item("service", event.service)
        # PERF: most spans still have the service that was resolved when they started.
        if service is None or service != event._start_service or service != span.service or config.service_mapping:
            set_service_and_source(
                span, service, event.integration_config, default_service_key=event.default_service_key
            )

    exc_type, exc_value, exc_traceback = exc_info
    error = event.error
    if (
        exc_type
        and exc_value
        and exc_traceback
        and not isinstance(exc_value, event.ignored_exceptions)
        and _is_error(event, exc_value)
    ):
        span.set_exc_info(exc_type, exc_value, exc_traceback)
    elif isinstance(error, BaseException):
        _set_error(span, error)
    elif ctx.get_item("should_set_traceback", False):
        span.set_traceback()
    if isinstance(error, OperationError):
        _set_error(span, error)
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
    if event.activate_distributed_headers and integration_config:
        activate_distributed_headers(
            tracer,
            int_config=integration_config,
            request_headers=getattr(event, "distributed_request_headers", None)
            or getattr(event, "request_headers", None),
            override=getattr(event, "distributed_headers_config_override", None),
        )

    child_of: Optional[Union[Span, Context]] = None
    inferred_proxy_services_enabled = config._inferred_proxy_services_enabled
    if inferred_proxy_services_enabled:
        # TODO(IDM): Subscriber should be added for Inferred Proxy span handling
        # dispatch event for checking headers and possibly making an inferred proxy span
        core.dispatch("inferred_proxy.start", (ctx, {}, event.use_active_context))
        # an inferred span that was created is the parent
        child_of = ctx.get_item("span_kwargs", {}).get("child_of")
    if child_of is None:
        parent = event.parent
        if parent is not None:
            child_of = find_span_on_context(parent) if isinstance(parent, core.ExecutionContext) else parent
        elif event.use_active_context:
            child_of = tracer.context_provider.active()
        else:
            child_of = event.distributed_context

    service_mode = event.service_mode
    # Without a config nothing sets the service after the start.
    inherit_service = service_mode is ServiceMode.RESOLVE_AFTER_START and integration_config is not None
    span = tracer.start_span(
        event.operation_name,
        child_of,
        None if inherit_service else event.service,
        event.resource,
        event.span_type,
        event.activate,
    )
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

    if service_mode is not ServiceMode.KEEP and integration_config is not None:
        event._start_service = event.service or ctx.get_item("service") or ""
        set_service_and_source(
            span,
            event._start_service,
            integration_config,
            default_service_key=event.default_service_key,
        )
    store_span_on_context(ctx, span)

    if inferred_proxy_services_enabled:
        # TODO(IDM): Subscriber should be added for Inferred Proxy span handling
        # dispatch event for inferred proxy finish
        core.dispatch("inferred_proxy.finish", (ctx,))

    return span


# PERF: the names of the lifecycle events of each context identifier, which every span looks up.
_LIFECYCLE_EVENTS: dict[str, tuple[str, str, str]] = {}


def _add_lifecycle_events(identifier: str) -> tuple[str, str, str]:
    names = _LIFECYCLE_EVENTS[identifier] = (
        f"{SpanLifecycleEvents.SPAN_STARTING.value}.{identifier}",
        f"{SpanLifecycleEvents.SPAN_STARTED.value}.{identifier}",
        f"{SpanLifecycleEvents.SPAN_FINISHING.value}.{identifier}",
    )
    return names


class TracingSubscriber(ContextSubscriber[TracingEventType], Generic[TracingEventType]):
    """Subscriber that automatically manages span lifecycle for SpanContextEvent.

    This base class handles span creation and finishing, so subclasses only need to
    override on_started/on_ended for their specific logic.

    It also dispatches span lifecycle events with (ctx,), suffixed with the context identifier, so other products
    can take part in the span:
    - span.starting.<identifier>: before the span is created, the event can still be changed
    - span.started.<identifier>: after the span is created and on_started handlers ran
    - span.finishing.<identifier>: before on_ended handlers run and the span is finished

    Integrations can change event.tags, event.resource and event.error until the context ends. The changes to tags and
    resource are on the span when on_ended handlers run.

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
        identifier = ctx.identifier
        starting, started, _ = _LIFECYCLE_EVENTS.get(identifier) or _add_lifecycle_events(identifier)
        if core.has_listeners(starting):
            core.dispatch(starting, (ctx,))
        cls._prepare_span(ctx)
        _start_span(ctx)
        for handler in cls._started_handlers:
            handler(ctx)
        if core.has_listeners(started):
            core.dispatch(started, (ctx,))

    @classmethod
    def _on_context_ended(
        cls,
        ctx: core.ExecutionContext[TracingEventType],
        exc_info: tuple[Optional[type], Optional[BaseException], Optional[TracebackType]],
    ) -> None:
        if find_span_on_context(ctx) is None:
            # The start failed before the span existed. Handlers would take the enclosing span for it and finish that.
            return
        try:
            try:
                identifier = ctx.identifier
                _, _, finishing = _LIFECYCLE_EVENTS.get(identifier) or _add_lifecycle_events(identifier)
                if core.has_listeners(finishing):
                    core.dispatch(finishing, (ctx,))
            finally:
                event = ctx.event
                if event.tags != event._start_tags or event.resource != event._start_resource:
                    _set_changes_since_start(ctx)
                for handler in cls._ended_handlers:
                    handler(ctx, exc_info)
        finally:
            if ctx.event._end_span:
                _finish_span(ctx, exc_info)


class ContextUpdateSubscriber(Subscriber):
    event_names: Sequence[str] = (ContextUpdateEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: ContextUpdateEvent) -> None:
        event = event_instance
        span = tracer.current_span() if event.context is None else find_span_on_context(event.context)
        if span is None:
            return
        if event.resource is not None:
            set_instrumentation_resource(span, event.resource)
        for key, value in event.tags.items():
            span._set_attribute(key, value)
        if event.error is not None:
            _set_error(span, event.error)
        if event.keep:
            span._override_sampling_decision(USER_KEEP)


class SpanExceptionSubscriber(Subscriber):
    event_names = (ContextExceptionEvent.event_name,)

    @classmethod
    def on_event(cls, event: ContextExceptionEvent) -> None:
        span = find_span_on_context(event.context)
        exc_type, exc_value, traceback = event.exc_info
        if span is None or exc_type is None or exc_value is None or traceback is None:
            return
        if _is_error(getattr(event.context, "event", None), exc_value):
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

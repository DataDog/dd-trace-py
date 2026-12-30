from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from enum import Enum
from typing import TYPE_CHECKING
from typing import Any
from typing import ClassVar
from typing import Optional
from typing import Union
from typing import cast

from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
from ddtrace.internal.core.events import Event
from ddtrace.internal.core.events import event_field
from ddtrace.internal.core.events.database import DatabaseOperationBaseEvent
from ddtrace.internal.core.events.update import OperationError
from ddtrace.internal.settings.integration import IntegrationConfig


if TYPE_CHECKING:
    # DEV: potential source of circular import in the future
    from ddtrace._trace.provider import ActiveTrace


class TracingEvents(Enum):
    SPAN_LIFECYCLE = "span.lifecycle"


class ServiceMode(Enum):
    """How the span of a TracingEvent gets its service and its service source tag (_dd.svc_src).

    The modes keep the service source and version tags of integrations that predate the event API. New integrations
    use RESOLVE.
    """

    # Start with event.service, then apply service mapping and set the source, again when the span finishes.
    RESOLVE = "resolve"
    # As RESOLVE, but only when the span starts. Completion keeps a service that was replaced in between.
    RESOLVE_ONCE = "resolve_once"
    # Start with the inherited service, then apply event.service as RESOLVE does, once. The span gets the version
    # tag of the service it inherited. Without an integration config, start with event.service.
    RESOLVE_AFTER_START = "resolve_after_start"
    # Keep the service and source chosen at creation: event.service, or the inherited ones when it is None.
    KEEP = "keep"


@dataclass
class TracingEvent(Event):
    """TracingEvent is a specialization of Event. It enforces minimal tracing attributes
    on any TracingEvent. Its purpose is to be used with core.context_with_event.
    """

    event_name = TracingEvents.SPAN_LIFECYCLE.value

    # None leaves the span without a type.
    span_type: ClassVar[Optional[str]]
    # An empty kind leaves the span without a span.kind tag.
    span_kind: ClassVar[str]

    # These attributes are required but can be known only at instance-creation time.
    # None leaves the span without a component tag.
    component: Optional[str] = event_field()
    integration_config: IntegrationConfig = event_field()

    # operation_name must be provided at __post_init__.
    # This allows to deal with constant and non constant operation name
    # while still enforcing the value
    operation_name: str = field(init=False)

    tags: dict[str, str] = field(default_factory=dict)
    # if False, handlers should not finish a span when the Context finishes.
    _end_span: bool = field(default=True, init=False)

    # Optional tracing related attributes
    activate: bool = True  # if False, does not activate the span as active span context
    use_active_context: bool = True  # if True, use the active span ctx as parent
    service: Optional[str] = None
    distributed_context: Optional["ActiveTrace"] = None  # if set, use the context as parent
    # If set, the parent, whatever is active: a span, a trace context, which makes the span a local root, or the span of
    # another open or ended execution context. As with child_of, finishing an activated span activates its parent.
    parent: Optional[Union["ActiveTrace", core.ExecutionContext[Any]]] = None
    resource: Optional[str] = None
    measured: bool = True
    activate_distributed_headers: bool = False
    service_mode: ServiceMode = ServiceMode.RESOLVE
    # The integration config key of the default service, for integrations with one default per operation.
    default_service_key: str = "_default_service"
    # When the operation started, for spans created after it. None starts the span now.
    start_ns: Optional[int] = None
    # When the operation finished, in seconds, for contexts ended after it. None finishes the span now.
    finish_time: Optional[float] = None
    # Decides whether an exception that ends the context marks the span as an error. None: every exception does.
    is_error: Optional[Callable[[BaseException], bool]] = None
    # Exceptions that are not an error of the span, also when other code records them on it. Prefer it to is_error,
    # which is for decisions that depend on more than the type and only applies to the exception that ends the context.
    ignored_exceptions: tuple[type[BaseException], ...] = ()
    # An error that the library reported. An OperationError replaces the type and message of an exception that ends the
    # context, whose stack stays. An exception here is only used if no other ends the context.
    error: Optional[Union[BaseException, OperationError]] = None

    # The tags and the resource that the span started with. The span gets later changes to them when it finishes.
    _start_tags: Optional[dict[str, str]] = field(default=None, init=False)
    _start_resource: Optional[str] = field(default=None, init=False)

    @classmethod
    def create(
        cls,
        component: Optional[str],
        integration_config: Optional["IntegrationConfig"],
        operation_name: str,
        span_type: Optional[str],
        span_kind: str,
        tags: Optional[Mapping[str, str]] = None,
        activate: bool = True,
        use_active_context: bool = True,
        service: Optional[str] = None,
        distributed_context: Optional["ActiveTrace"] = None,
        parent: Optional[Union["ActiveTrace", core.ExecutionContext[Any]]] = None,
        resource: Optional[str] = None,
        measured: bool = True,
        activate_distributed_headers: bool = False,
        service_mode: ServiceMode = ServiceMode.RESOLVE,
        start_ns: Optional[int] = None,
        is_error: Optional[Callable[[BaseException], bool]] = None,
        ignored_exceptions: tuple[type[BaseException], ...] = (),
    ) -> "TracingEvent":
        """This methods allow to dispatch a TracingEvent to create/finish a span
        without having to define a subclass when the span has no additional properties.

        This should be used as a replacement to the for context_name in (): _start_span/_finish_span
        in trace_handlers.py

        Without an integration_config, the span does not report an integration as the source of its service.
        """

        event = cls(
            component=component,
            # The fields of categories that need the config stay non-optional, only plain spans can go without.
            integration_config=cast(IntegrationConfig, integration_config),
            tags=dict(tags or {}),
            activate=activate,
            use_active_context=use_active_context,
            service=service,
            distributed_context=distributed_context,
            parent=parent,
            resource=resource,
            measured=measured,
            activate_distributed_headers=activate_distributed_headers,
            service_mode=service_mode,
            start_ns=start_ns,
            is_error=is_error,
            ignored_exceptions=ignored_exceptions,
        )
        event.operation_name = operation_name
        setattr(event, "span_type", span_type)
        setattr(event, "span_kind", span_kind)
        return event


@dataclass
class DatabaseOperationEvent(DatabaseOperationBaseEvent, TracingEvent):
    """A traced SQL query, connection, or transaction operation."""

    event_name = "database.operation"
    span_kind = SpanKind.CLIENT
    span_type = SpanTypes.SQL

    # TracingEvent derives operation_name in __post_init__; database callers pass the schematized name.
    operation_name: str = event_field()


@dataclass
class DatastoreOperationEvent(DatabaseOperationEvent):
    """A traced operation of a non-SQL datastore, handled as a DatabaseOperationEvent.

    Each datastore has its own span type. Its operation name can be schematized or literal.
    """

    # Override ClassVar from TracingEvent with an instance field, since datastores differ only by this value.
    span_type: str = event_field()  # type: ignore[misc]  # ty: ignore[incompatible-attribute-override]

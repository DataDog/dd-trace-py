from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import ClassVar
from typing import Optional

from ddtrace._trace.events import TracingEvent
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
from ddtrace.internal.constants import WEB_REQUEST_STARTING_EVENT
from ddtrace.internal.core.events import Event
from ddtrace.internal.core.events import event_field
from ddtrace.internal.core.http import HttpRequestBaseEvent
from ddtrace.internal.schema import SpanDirection
from ddtrace.internal.schema import schematize_url_operation


class WebFrameworkEvents(str, Enum):
    WEB_REQUEST = "web.request"
    WEB_REQUEST_STARTING = WEB_REQUEST_STARTING_EVENT
    WSGI_REQUEST = "web.request.wsgi"
    WSGI_RESPONSE = "web.response.wsgi"
    WEB_REQUEST_INSPECT = "web.request.inspect"
    WEB_RESPONSE_STARTED = "web.response.started"


@dataclass
class WebFrameworkRequestEvent(HttpRequestBaseEvent, TracingEvent):
    event_name = WebFrameworkEvents.WEB_REQUEST.value

    span_type = SpanTypes.WEB
    span_kind = SpanKind.SERVER

    # Whether header keys should preserve their original casing during extraction.
    headers_case_sensitive: bool = event_field()

    # Set at completion when a framework exception represents an HTTP response.
    response_from_exception: bool = event_field(default=False)

    # Optional per-request override for distributed tracing header activation.
    distributed_headers_config_override: Optional[bool] = event_field(default=None)

    # Headers to extract the distributed context from, when they differ from request_headers.
    # WSGI passes its environ so legacy baggage keys keep their names (HTTP_OT_BAGGAGE_USER_ID
    # extracts as user_id, while the normalized ot-baggage-user-id would extract as user-id).
    distributed_request_headers: Optional[Mapping[str, str]] = event_field(default=None)

    # Allow fallback resource naming (for example "METHOD STATUS") when no route/resource is set.
    allow_default_resource: bool = event_field(default=False)

    # Internal flag indicating fallback resource naming should be applied at finish.
    set_resource: bool = event_field(default=False)

    # Framework-resolved route template/path used for http.route and resource enrichment.
    request_route: Optional[str] = event_field(default=None)

    # Optional per-request override for query string tagging.
    # aiohttp supports app-level trace_query_string that can differ from integration_config.
    trace_query_string: Optional[bool] = event_field(default=None)

    # Use to add additional tags after the span was created
    additional_tags: dict[str, str] = event_field(default_factory=dict)

    # Address of the connected peer, reported as the network peer IP.
    peer_ip: Optional[str] = event_field(default=None)

    # Tag the request (method, URL, query, headers and peer IP) when the span starts, so listeners
    # see it while the handler runs and completion does not overwrite later changes.
    tag_request_on_start: bool = event_field(default=False)

    # Tag the response status and headers when the response starts (WebFrameworkResponseStartedEvent)
    # instead of at completion, so changes made while the response streams survive.
    tag_response_on_start: bool = event_field(default=False)

    # Internal flag set once response-start tagging succeeds; completion tags the response otherwise.
    response_tagged_on_start: bool = event_field(default=False)

    # Whether completion tags HTTP request and response metadata. Integrations that tag it
    # as it happens disable this so changes made before completion are not overwritten.
    tag_http_meta_on_end: ClassVar[bool] = True
    # Set by a web.request.inspect listener to replace callback execution with a status, headers, and byte body.
    response_override: Optional[tuple[int, Mapping[str, str], bytes]] = event_field(default=None)

    def __post_init__(self) -> None:
        self.operation_name = schematize_url_operation(
            self.http_operation, protocol="http", direction=SpanDirection.INBOUND
        )


@dataclass
class WSGIRequestEvent(WebFrameworkRequestEvent):
    """A WSGI request whose context ends after its response iterable completes."""

    event_name = WebFrameworkEvents.WSGI_REQUEST.value

    # Request start and the start_response hooks tag WSGI requests and responses.
    tag_http_meta_on_end = False
    # The service is resolved at request start. Span modifiers and applications may replace
    # it before the response finishes streaming, so completion does not resolve it again.
    resolve_service_on_end = False


@dataclass
class WebFrameworkResponseStartedEvent(Event):
    """The response status and headers on context's request event are known; the body may still stream."""

    event_name = WebFrameworkEvents.WEB_RESPONSE_STARTED.value

    context: core.ExecutionContext[WebFrameworkRequestEvent]


@dataclass
class WSGIResponseEvent(Event):
    """A WSGI response iterable returned by the application, nested in its request context."""

    event_name = WebFrameworkEvents.WSGI_RESPONSE.value

    component: str = event_field()
    operation_name: str = event_field()

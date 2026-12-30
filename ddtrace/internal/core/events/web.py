"""Events of a web request, shared by the server integrations and the products that act on requests.

Each event marks one moment of a request, and WebRequestBaseEvent holds the fields that they share. Integrations
dispatch them inside the request context, or a context below it, and fill the fields with library data.
Products listen and answer through the fields documented as written by products. Dispatching is always synchronous;
only WebRequestBodyEvent.pending is awaited, by async integrations.

Contracts import neither the settings nor the blocking exception, so an IntegrationConfig is typed as Any here and a
BlockingException as BaseException. Listeners read the configuration from the config property, and those that need
framework objects check WebRequestBaseEvent.framework.
"""

from collections.abc import Awaitable
from collections.abc import Mapping
from collections.abc import MutableMapping
from dataclasses import dataclass
from typing import Any
from typing import Callable
from typing import Optional
from typing import Union

from ddtrace.internal import core
from ddtrace.internal.compat import ExcInfoType
from ddtrace.internal.core.events import Event
from ddtrace.internal.core.events import event_field
from ddtrace.internal.core.events.update import ContextUpdateEvent


# Status, headers and body sent instead of the response of the application.
ResponseOverride = tuple[int, Mapping[str, str], bytes]


def _reporting_config(integration_config: Any, context: Optional[core.ExecutionContext[Any]]) -> Any:
    if integration_config is not None:
        return integration_config
    if context is None:
        raise ValueError("integration_config is required without a context")
    return context.event.integration_config


@dataclass
class WebRequestBaseEvent(Event):
    """Fields shared by the events that need the request context. Pass all fields by keyword."""

    context: core.ExecutionContext[Any] = event_field()
    # Set by integrations that report on a context opened by another integration, for example Django on the request
    # context of the ASGI middleware, and by events that can fire after the request context ended, which no longer has
    # its event then. None: the configuration of the context.
    integration_config: Any = event_field(default=None)

    @property
    def config(self) -> Any:
        """The configuration of the integration that reports this event."""
        return _reporting_config(self.integration_config, self.context)

    @property
    def framework(self) -> str:
        """The name of the integration that reports this event."""
        name: str = self.config.integration_name
        return name


@dataclass
class WebRequestUpdateEvent(ContextUpdateEvent):
    """HTTP metadata learned after the request span started. Only the fields that are set are reported."""

    event_name = "web.request.update"

    # As in WebRequestBaseEvent. Required without a context.
    integration_config: Any = event_field(default=None)
    # The route in resource. OTel semantics name the span from it, also when the span does not report http.route.
    resource_route: Optional[str] = event_field(default=None)
    measured: bool = event_field(default=False)
    method: Optional[str] = event_field(default=None)
    url: Optional[str] = event_field(default=None)
    raw_uri: Optional[str] = event_field(default=None)
    query: Any = event_field(default=None)
    parsed_query: Optional[Mapping[str, Any]] = event_field(default=None)
    request_headers: Optional[Mapping[str, str]] = event_field(default=None)
    # Whether request_headers keeps the case of the names, so looking one up has to compare all of them.
    headers_case_sensitive: bool = event_field(default=False)
    request_cookies: Optional[Mapping[str, str]] = event_field(default=None)
    path_params: Any = event_field(default=None)
    route: Optional[str] = event_field(default=None)
    peer_ip: Optional[str] = event_field(default=None)
    status_code: Union[int, str, None] = event_field(default=None)
    response_headers: Optional[Mapping[str, str]] = event_field(default=None)
    response_cookies: Optional[dict[str, str]] = event_field(default=None)

    @property
    def config(self) -> Any:
        """The configuration of the integration that reports this event."""
        return _reporting_config(self.integration_config, self.context)


@dataclass
class WebRequestBodyEvent(WebRequestBaseEvent):
    """The request body can be read, before the application reads it.

    A product that consumes the body must leave it readable: rewind or replace wsgi.input in environ, or replace
    receive.
    """

    event_name = "web.request.body"

    request: Any = event_field()
    # WSGI: the environ the application gets. ASGI: None.
    environ: Optional[MutableMapping[str, Any]] = event_field(default=None)
    # ASGI: the receive callable the application gets. Written by products.
    receive: Optional[Callable[[], Awaitable[Any]]] = event_field(default=None)
    # Written by products that have to await the body. Integrations await it, then read receive back. It handles its
    # own errors, since they would reach the application.
    pending: Optional[Awaitable[None]] = event_field(default=None)


@dataclass
class WebRequestHandleEvent(WebRequestBaseEvent):
    """The framework is about to run application code with this request object."""

    event_name = "web.request.handle"

    request: Any = event_field()


@dataclass
class WebRequestInspectEvent(WebRequestBaseEvent):
    """The metadata reported so far is complete enough to decide whether the request goes on."""

    event_name = "web.inspect"

    # Leave a request that was blocked earlier alone, because the response being sent is the blocking one.
    skip_blocked: bool = event_field(default=False)
    # Written by products when the request is blocked, by this inspection or, without skip_blocked, before it.
    # Integrations raise it, or send blocked_response().
    blocking_exception: Optional[BaseException] = event_field(default=None)


@dataclass
class WebViewCallEvent(WebRequestBaseEvent):
    """A view is about to be called."""

    event_name = "web.view.call"

    # Written by products to change the arguments of the view.
    args: tuple[Any, ...] = event_field(default=())
    kwargs: dict[str, Any] = event_field(default_factory=dict)
    # Written by products to replace the call.
    response_override: Optional[ResponseOverride] = event_field(default=None)


@dataclass
class WebResponseBodyEvent(WebRequestBaseEvent):
    """The application produced the response body, or a part of it, and it was not sent yet.

    Integrations that know the status at this point set status_code: products then judge the status and headers, and
    after them the body, before anything is sent.
    """

    event_name = "web.response.body"

    body: Any = event_field()
    # None if they were reported with an earlier part.
    headers: Any = event_field()
    is_chunk: bool = event_field(default=False)
    # The chunk goes through a nested ASGI layer. The outer layer reports it too, so it is not collected twice.
    is_subapp: bool = event_field(default=False)
    # With status_code, body is the list of buffered parts.
    status_code: Optional[int] = event_field(default=None)
    # The response is the one of a blocked request, so it is only described. Read with status_code.
    is_blocked: bool = event_field(default=False)
    # Written by products, for chunks and with status_code, when the request is blocked. Integrations raise it instead
    # of sending.
    blocking_exception: Optional[BaseException] = event_field(default=None)


@dataclass
class WebRequestReturnedEvent(WebRequestBaseEvent):
    """The application returned or failed. Its response may still have to be iterated."""

    event_name = "web.request.returned"

    exc_info: ExcInfoType = event_field()


@dataclass
class WebRequestBlockedEvent(WebRequestBaseEvent):
    """Asks for the response of a blocked request. Integrations call blocked_response() instead of dispatching it."""

    event_name = "web.request.blocked"

    exception: Optional[BaseException] = event_field()
    method: Optional[str] = event_field()
    # Only called for blocked requests. It can fail on malformed ones.
    get_url: Callable[[], Optional[str]] = event_field()
    query: Optional[str] = event_field()
    # The path as sent by the client, when get_url returns a decoded one.
    raw_uri: Optional[str] = event_field(default=None)
    # Written by products when the request is blocked.
    response_override: Optional[ResponseOverride] = event_field(default=None)

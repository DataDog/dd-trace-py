"""Shared inspection events and compatibility imports for tracing contracts."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from typing import Optional
from typing import Union

from ddtrace._trace.web_framework import WebFrameworkEvents as WebFrameworkEvents
from ddtrace._trace.web_framework import WebFrameworkRequestEvent as WebFrameworkRequestEvent
from ddtrace._trace.web_framework import WebFrameworkResponseStartedEvent as WebFrameworkResponseStartedEvent
from ddtrace.internal.core.events import Event
from ddtrace.internal.core.events.http import HttpServerRequestEvent
from ddtrace.internal.utils import Block_config


@dataclass
class WebFrameworkRequestInspectEvent(Event):
    """Request data available before invoking the route callback; the body is not consumed."""

    # Distinct from WebFrameworkEvents.WEB_REQUEST_INSPECT, which Bottle dispatches with a bare request event.
    event_name = "web.request.inspect.shared"
    # Typed as the product-agnostic server request so subscribers do not depend on tracing events.
    request_event: HttpServerRequestEvent
    peer_ip: Optional[str]
    # Repeated cookie names map to a list of values.
    cookies: Mapping[str, Union[str, list[str]]]
    path_params: Mapping[str, Any]


@dataclass
class WebFrameworkResponseInspectEvent(Event):
    """Response metadata populated before inspecting or replacing the callback outcome."""

    event_name = "web.response.inspect"
    request_event: HttpServerRequestEvent


@dataclass
class WebFrameworkBlockResponseEvent(Event):
    """Subscribers may supply a status, headers, and body before dispatch returns."""

    event_name = "web.response.block"
    block: Block_config
    response: Optional[tuple[int, Mapping[str, str], bytes]] = None

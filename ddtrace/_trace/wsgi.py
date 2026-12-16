from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from ddtrace._trace.web_framework import WebFrameworkRequestEvent
from ddtrace.internal.core.events import Event
from ddtrace.internal.core.events import event_field


class WSGIEvents(str, Enum):
    REQUEST = "web.request.wsgi"
    RESPONSE = "web.response.wsgi"


@dataclass
class WSGIRequestEvent(WebFrameworkRequestEvent):
    """A WSGI request whose context ends after its response iterable completes."""

    event_name = WSGIEvents.REQUEST.value

    # Request start and the start_response hooks tag WSGI requests and responses.
    tag_http_meta_on_end = False
    # The service is resolved at request start. Span modifiers and applications may replace
    # it before the response finishes streaming, so completion does not resolve it again.
    resolve_service_on_end = False

    # The WSGI environ, used to extract the distributed context instead of request_headers so
    # legacy baggage keys keep their names (HTTP_OT_BAGGAGE_USER_ID extracts as user_id, while
    # the normalized ot-baggage-user-id would extract as user-id).
    distributed_request_headers: Optional[Mapping[str, str]] = event_field(default=None)


@dataclass
class WSGIResponseEvent(Event):
    """A WSGI response iterable returned by the application, nested in its request context."""

    event_name = WSGIEvents.RESPONSE.value

    component: str = event_field()
    operation_name: str = event_field()

from collections.abc import MutableMapping
from dataclasses import dataclass
from enum import Enum
from typing import Callable
from typing import Optional
from typing import Union

from ddtrace._trace.events import TracingEvent
from ddtrace.contrib._events.http import HttpBaseEvent
from ddtrace.contrib._events.http import HttpRequestBaseEvent
from ddtrace.contrib._events.http import _HttpResponse
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes
from ddtrace.internal.core.events import event_field
from ddtrace.internal.logger import get_logger
from ddtrace.internal.schema import schematize_url_operation
from ddtrace.internal.schema.span_attribute_schema import SpanDirection


log = get_logger(__name__)


class HttpClientEvents(Enum):
    HTTP_REQUEST = "http.client.request"
    HTTPX_REQUEST = "httpx.request"
    HTTP_SEND_REQUEST = "http.client.send_request"
    HTTPX_SEND_REQUEST = "httpx.send_request"


@dataclass
class HttpClientRequestEvent(HttpRequestBaseEvent, TracingEvent):
    """HTTP client request event"""

    event_name = HttpClientEvents.HTTP_REQUEST.value

    span_kind = SpanKind.CLIENT
    span_type = SpanTypes.HTTP

    # None when the library rejects the call before the request is known, or for what WebRequestUpdateEvent reports.
    request_url: Optional[str] = event_field()  # type: ignore[assignment]  # ty: ignore[incompatible-attribute-override]
    request_method: Optional[str] = event_field()  # type: ignore[assignment]  # ty: ignore[incompatible-attribute-override]
    request_headers: Optional[MutableMapping[str, str]] = event_field()  # type: ignore[assignment]  # ty: ignore[incompatible-attribute-override]
    # The integration reports the method, URL, query and headers of the request with WebRequestUpdateEvent. Completion
    # then leaves them alone, since the application may have replaced them on the open span.
    tagged_by_updates: bool = event_field(default=False)
    # Inject the headers of this span also if a library above, which has its own span, already injected its own.
    inject_if_suppressed: bool = event_field(default=False)
    target_host: Optional[str] = event_field(default=None)
    retries_remain: Optional[Union[int, str]] = event_field(default=None)
    server_address: Optional[str] = event_field(default=None)
    response: Optional[_HttpResponse] = event_field(default=None)

    def __post_init__(self) -> None:
        self.operation_name = schematize_url_operation(
            self.http_operation, protocol="http", direction=SpanDirection.OUTBOUND
        )

    def set_response(self, response: _HttpResponse) -> None:
        super().set_response(response)
        self.response = response


@dataclass
class HttpClientSendEvent(HttpBaseEvent):
    """HTTP client send event

    This represents individual requests in a single http client call.
    Examples are managed auth flows and redirect requests.
    """

    event_name = HttpClientEvents.HTTP_SEND_REQUEST.value
    request_body: Callable[[], Union[str, bytes]] = event_field()

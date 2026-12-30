from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from typing import Optional

from ddtrace._trace.events import TracingEvent
from ddtrace.ext import SpanTypes
from ddtrace.internal import core
from ddtrace.internal.core.events import event_field


def _is_failure(exc: BaseException) -> bool:
    # Servers cancel a pending receive when they shut down or the request ends.
    return isinstance(exc, Exception)


@dataclass
class WebSocketMessageEvent(TracingEvent):
    """A server receiving a websocket message, sending one, or closing the connection from either side.

    The span describes the message and links to the enclosing span when the operation ends, so message can be set
    after waiting for it. Without a message, the span reports only the operation: receiving the connection request.
    """

    event_name = "websocket.message"
    span_type = SpanTypes.WEBSOCKET
    # The component and kind are reported together with the message.
    span_kind = ""

    component: Optional[str] = event_field(default=None)
    measured: bool = event_field(default=False)
    is_error: Optional[Callable[[BaseException], bool]] = event_field(default=_is_failure)
    # Only the explicit parent counts. None starts a new trace.
    use_active_context: bool = event_field(default=False)

    # The ASGI connection scope.
    scope: Mapping[str, Any] = event_field()
    # The context of the handshake request. Messages belong to its service.
    request_context: core.ExecutionContext[Any] = event_field()
    message: Optional[Mapping[str, Any]] = event_field(default=None)
    is_incoming: bool = event_field()
    is_close: bool = event_field(default=False)

    def __post_init__(self) -> None:
        if self.is_close:
            self.operation_name = "websocket.close"
        else:
            self.operation_name = "websocket.receive" if self.is_incoming else "websocket.send"
        self.resource = f"websocket {self.scope.get('path', '')}"

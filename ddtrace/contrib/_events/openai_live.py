"""Product observer handoff for a primary OpenAI Live WebSocket."""

from dataclasses import dataclass
from typing import Any
from typing import Optional
from typing import Protocol

from ddtrace.internal.core.events import Event


class LiveSessionObserver(Protocol):
    def on_client_event(self, event: Any) -> None: ...
    def on_server_event(self, event: Any) -> None: ...
    def finish_session(self) -> None: ...


@dataclass
class OpenAILiveSessionEvent(Event):
    event_name = "openai.live.session"
    client: Any
    observer: Optional[LiveSessionObserver] = None
    capture_context: Optional[object] = None

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from typing import Protocol

from ddtrace.internal.core.events import Event


class WebDriver(Protocol):
    """The part of a W3C WebDriver client that products use to act on the browser."""

    @property
    def capabilities(self) -> Mapping[str, Any]: ...

    def add_cookie(self, cookie_dict: dict[str, Any]) -> None: ...

    def delete_cookie(self, name: str) -> None: ...

    def execute_script(self, script: str) -> Any: ...


@dataclass
class BrowserPageLoadedEvent(Event):
    """A browser automation library finished loading a page."""

    event_name = "browser.page.loaded"

    driver: WebDriver
    driver_name: str
    driver_version: str


@dataclass
class BrowserClosingEvent(Event):
    """A browser automation library is about to close a window or the whole browser."""

    event_name = "browser.closing"

    driver: WebDriver
    # How long the library waits for the browser to send its data before it closes
    flush_wait_ms: int = 0

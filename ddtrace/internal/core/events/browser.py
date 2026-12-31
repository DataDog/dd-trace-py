from dataclasses import dataclass
from typing import Any

from ddtrace.internal.core.events import Event


@dataclass
class BrowserPageLoadedEvent(Event):
    """A browser automation library finished loading a page."""

    event_name = "browser.page.loaded"

    # A W3C WebDriver client
    driver: Any
    driver_name: str
    driver_version: str


@dataclass
class BrowserClosingEvent(Event):
    """A browser automation library is about to close a window or the whole browser."""

    event_name = "browser.closing"

    # A W3C WebDriver client
    driver: Any
    # How long the library waits for the browser to send its data before it closes
    flush_wait_ms: int

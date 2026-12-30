"""Correlates browser tests with the RUM sessions of the pages they load.

Loaded through the ddtrace.integration_hooks entry point when a browser automation integration is patched.
"""

import time
import typing as t

from ddtrace import config
from ddtrace.internal.core.events.browser import BrowserClosingEvent
from ddtrace.internal.core.events.browser import BrowserPageLoadedEvent
from ddtrace.internal.core.subscriber import Subscriber
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings import env
from ddtrace.trace import Span
from ddtrace.trace import tracer


log = get_logger(__name__)

_COOKIE_NAME = "datadog-ci-visibility-test-execution-id"

_RUM_STOP_SESSION_SCRIPT = """
if (window.DD_RUM && window.DD_RUM.stopSession) {
    window.DD_RUM.stopSession();
    return true;
} else {
    return false;
}
"""

_DEFAULT_FLUSH_SLEEP_MS = 500


def _get_flush_sleep_ms() -> int:
    env_flush_sleep_ms = env.get("DD_CIVISIBILITY_RUM_FLUSH_WAIT_MILLIS")
    if env_flush_sleep_ms is None:
        return _DEFAULT_FLUSH_SLEEP_MS

    try:
        return int(env_flush_sleep_ms)
    except Exception:  # noqa E722
        log.warning(
            "Could not convert DD_CIVISIBILITY_RUM_FLUSH_WAIT_MILLIS value %s to int, using default: %s",
            env_flush_sleep_ms,
            _DEFAULT_FLUSH_SLEEP_MS,
        )
        return _DEFAULT_FLUSH_SLEEP_MS


config._add(
    "selenium",
    dict(flush_sleep_ms=_get_flush_sleep_ms()),
)


def _active_test_span() -> t.Optional[Span]:
    root_span = tracer.current_root_span()
    if root_span is None or root_span.get_tag("type") != "test":
        return None
    return root_span


def _set_unique_tag(span: Span, tag: str, value: t.Any) -> None:
    """Set the tag, or empty it if the test already reported another value."""
    existing_value = span.get_tag(tag)
    if existing_value is None:
        span.set_tag(tag, value)
    elif existing_value not in ["", value]:
        span.set_tag(tag, "")


class BrowserPageLoadedSubscriber(Subscriber):
    event_names = (BrowserPageLoadedEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: BrowserPageLoadedEvent) -> None:
        test_span = _active_test_span()
        if test_span is None:
            return
        driver = event_instance.driver

        # The trace IDs for Test Visibility data using the CIVisibility protocol are 64-bit
        # TODO[ci_visibility]: properly identify whether to use 64 or 128 bit trace_ids
        driver.add_cookie({"name": _COOKIE_NAME, "value": str(test_span.trace_id % 2**64)})

        test_span.set_tag("test.is_browser", "true")
        test_span.set_tag("test.browser.driver", event_instance.driver_name)
        test_span.set_tag("test.browser.driver_version", event_instance.driver_version)

        # A test that uses several browsers submits empty values for their name or version
        browser_name = driver.capabilities.get("browserName")
        browser_version = driver.capabilities.get("browserVersion")
        _set_unique_tag(test_span, "test.browser.name", browser_name)
        _set_unique_tag(test_span, "test.browser.version", browser_version)


class BrowserClosingSubscriber(Subscriber):
    event_names = (BrowserClosingEvent.event_name,)

    @classmethod
    def on_event(cls, event_instance: BrowserClosingEvent) -> None:
        test_span = _active_test_span()
        if test_span is None:
            return
        driver = event_instance.driver

        is_rum_active = driver.execute_script(_RUM_STOP_SESSION_SCRIPT)
        time.sleep(config.selenium.flush_sleep_ms / 1000)

        if is_rum_active:
            test_span.set_tag("test.is_rum_active", "true")

        driver.delete_cookie(_COOKIE_NAME)


def listen() -> None:
    BrowserPageLoadedSubscriber.register()
    BrowserClosingSubscriber.register()


def unlisten() -> None:
    BrowserPageLoadedSubscriber.unregister()
    BrowserClosingSubscriber.unregister()

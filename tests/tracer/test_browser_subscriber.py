"""Browser tests of any library that dispatches the browser events, without selenium."""

from unittest import mock

from ddtrace.internal import core
from ddtrace.internal.core.events.browser import BrowserClosingEvent
from ddtrace.internal.core.events.browser import BrowserPageLoadedEvent
from ddtrace.trace import tracer


COOKIE = "datadog-ci-visibility-test-execution-id"


def _driver() -> mock.Mock:
    driver = mock.Mock(capabilities={"browserName": "chrome", "browserVersion": "120.0"})
    driver.execute_script.return_value = True
    return driver


def _visit(driver: mock.Mock) -> None:
    core.dispatch_event(BrowserPageLoadedEvent(driver=driver, driver_name="other", driver_version="1.2"))
    core.dispatch_event(BrowserClosingEvent(driver=driver, flush_wait_ms=0))


def test_browser_test_of_another_library() -> None:
    driver = _driver()
    with mock.patch("ddtrace._trace.subscribers.browser.time.sleep") as sleep:
        # A new root span, because the pytest session that runs this file can have an active test span itself
        with tracer.start_span("test", activate=True) as span:
            span.set_tag("type", "test")
            _visit(driver)

    driver.add_cookie.assert_called_once_with({"name": COOKIE, "value": str(span.trace_id % 2**64)})
    driver.delete_cookie.assert_called_once_with(COOKIE)
    sleep.assert_called_once_with(0)
    tags = (
        "is_browser",
        "browser.driver",
        "browser.driver_version",
        "browser.name",
        "browser.version",
        "is_rum_active",
    )
    assert [span.get_tag(f"test.{tag}") for tag in tags] == ["true", "other", "1.2", "chrome", "120.0", "true"]


def test_no_active_test() -> None:
    driver = _driver()
    with tracer.start_span("not.a.test", activate=True):
        _visit(driver)
    assert driver.mock_calls == []

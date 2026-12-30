"""Browser tests of any library that dispatches the browser events, without selenium."""

from unittest import mock

from _pytest.pytester import Pytester
import pytest

from ddtrace.internal import core
from ddtrace.internal.core.events.browser import BrowserClosingEvent
from ddtrace.internal.core.events.browser import BrowserPageLoadedEvent
from ddtrace.testing.internal._registration import BROWSER_SUBSCRIBERS
from ddtrace.testing.internal.tracer_api.context import trace_context
from ddtrace.trace import tracer


COOKIE = "datadog-ci-visibility-test-execution-id"


@pytest.fixture
def browser_subscribers():
    registered = core.has_listeners(BrowserPageLoadedEvent.event_name)
    BROWSER_SUBSCRIBERS.register()
    # Registering again must not report a page twice
    BROWSER_SUBSCRIBERS.register()
    yield
    if not registered:
        BROWSER_SUBSCRIBERS.unregister()


def _driver() -> mock.Mock:
    driver = mock.Mock(capabilities={"browserName": "chrome", "browserVersion": "120.0"})
    driver.execute_script.return_value = True
    return driver


def _visit(driver: mock.Mock) -> None:
    core.dispatch_event(BrowserPageLoadedEvent(driver=driver, driver_name="other", driver_version="1.2"))
    core.dispatch_event(BrowserClosingEvent(driver=driver))


def test_browser_test_of_another_library(browser_subscribers) -> None:
    driver = _driver()
    with mock.patch("ddtrace.testing.internal.browser.time.sleep") as sleep, trace_context(True):
        span = tracer.current_root_span()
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


def test_no_active_test(browser_subscribers) -> None:
    driver = _driver()
    # A new root span, because the pytest session that runs this file can have an active test span itself
    with tracer.start_span("not.a.test", activate=True):
        _visit(driver)
    assert driver.mock_calls == []


# Installs the mocks at import time, so they are active before the nested process creates its session managers.
_NO_NETWORK_PLUGIN = """
from unittest.mock import patch

from tests.testing.mocks import mock_api_client_settings
from tests.testing.mocks import setup_standard_mocks

_api_client_patch = patch(
    "ddtrace.testing.internal.session_manager.APIClient", return_value=mock_api_client_settings()
)
_api_client_patch.start()
_standard_mocks = setup_standard_mocks()
_standard_mocks.__enter__()
"""


def test_nested_session_keeps_browser_subscribers(pytester: Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("_DD_CIVISIBILITY_USE_CI_CONTEXT_PROVIDER", raising=False)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.delenv("PYTEST_XDIST_TESTRUNUID", raising=False)
    monkeypatch.setenv("DD_CIVISIBILITY_CODE_COVERAGE_REPORT_UPLOAD_ENABLED", "false")
    pytester.makepyfile(
        dd_no_network=_NO_NETWORK_PLUGIN,
        inner="def test_inner(): pass",
        test_outer="""
        from unittest.mock import Mock

        import pytest

        from ddtrace.internal import core
        from ddtrace.internal.core.events.browser import BrowserPageLoadedEvent

        def _visit():
            driver = Mock(capabilities={})
            core.dispatch_event(BrowserPageLoadedEvent(driver=driver, driver_name="other", driver_version="1"))
            driver.add_cookie.assert_called_once()

        def test_first():
            _visit()
            assert pytest.main(["--ddtrace", "-p", "dd_no_network", "-p", "no:randomly", "inner.py"]) == 0

        def test_second():
            _visit()
        """,
    )
    result = pytester.runpytest_subprocess(
        "--ddtrace", "-p", "dd_no_network", "-p", "no:randomly", "-p", "no:cacheprovider", "test_outer.py"
    )
    result.assert_outcomes(passed=2)


@pytest.mark.subprocess
def test_patched_selenium_does_not_import_the_test_product() -> None:
    import sys
    from types import ModuleType

    from ddtrace.contrib.internal.selenium.patch import patch

    sys.modules["selenium"] = ModuleType("selenium")
    patch()
    assert "ddtrace.testing.internal.browser" not in sys.modules
    assert not [name for name in sys.modules if name.startswith("ddtrace.internal.ci_visibility")]

from __future__ import annotations

import typing as t

from wrapt.importer import when_imported

from ddtrace import config
from ddtrace.internal import core
from ddtrace.internal.core.events.browser import BrowserClosingEvent
from ddtrace.internal.core.events.browser import BrowserPageLoadedEvent
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings import env
from ddtrace.internal.wrapping.context import WrappingContext


log = get_logger(__name__)

T = t.TypeVar("T")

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


class SeleniumGetWrappingContext(WrappingContext):
    def __return__(self, value: T) -> T:
        try:
            core.dispatch_event(
                BrowserPageLoadedEvent(
                    driver=self.get_local("self"), driver_name="selenium", driver_version=get_version()
                )
            )
        except Exception:
            log.debug("Error reporting a loaded page", exc_info=True)

        # super(), not a bare return: the base __return__ is what pops this call's storage off
        # the context variable, and returning value directly leaks one dict per wrapped call.
        return super().__return__(value)


class SeleniumQuitWrappingContext(WrappingContext):
    def __enter__(self) -> SeleniumQuitWrappingContext:
        super().__enter__()

        try:
            core.dispatch_event(
                BrowserClosingEvent(driver=self.get_local("self"), flush_wait_ms=config.selenium.flush_sleep_ms)
            )
        except Exception:
            log.debug("Error reporting a closing browser", exc_info=True)

        return self


def get_version() -> str:
    import selenium

    try:
        return selenium.__version__
    except AttributeError:
        log.debug("Could not get Selenium version")
        return ""


def _supported_versions() -> dict[str, str]:
    return {"selenium": "*"}


def patch() -> None:
    import selenium

    if getattr(selenium, "_datadog_patch", False):
        return

    @when_imported("selenium.webdriver.remote.webdriver")
    def _(m):
        SeleniumGetWrappingContext(m.WebDriver.get).wrap()
        SeleniumQuitWrappingContext(m.WebDriver.quit).wrap()
        SeleniumQuitWrappingContext(m.WebDriver.close).wrap()

    selenium._datadog_patch = True


def unpatch() -> None:
    import selenium
    from selenium.webdriver.remote.webdriver import WebDriver

    if not getattr(selenium, "_datadog_patch", False):
        return

    SeleniumGetWrappingContext.extract(WebDriver.get).unwrap()
    SeleniumQuitWrappingContext.extract(WebDriver.quit).unwrap()
    SeleniumQuitWrappingContext.extract(WebDriver.close).unwrap()

    selenium._datadog_patch = False

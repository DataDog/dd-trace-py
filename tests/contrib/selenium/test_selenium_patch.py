import os


# The suite runs with "-c /dev/null", so the subprocess marker cannot find this file.
_APPLICATION = """
import sys

import selenium
from selenium.webdriver.remote.webdriver import WebDriver

from ddtrace import patch
from ddtrace.contrib.internal.selenium.patch import patch as patch_selenium
from ddtrace.contrib.internal.selenium.patch import unpatch
from ddtrace.trace import tracer

class FakeDriver(WebDriver):
    def __init__(self) -> None:
        self.caps = {"browserName": "chrome", "browserVersion": "120.0"}
        self.commands: list = []

    def execute(self, driver_command, params=None):
        self.commands.append((driver_command, params))
        return {"value": True}

def visit(span_type: str):
    driver = FakeDriver()
    with tracer.trace("browser.job") as span:
        span.set_tag("type", span_type)
        driver.get("http://localhost")
        driver.close()
    return span, driver.commands

def test_tags(span) -> dict:
    return {name: value for name, value in span.get_tags().items() if name.startswith("test.")}

patch(selenium=True)
unpatch()
span, commands = visit("test")
assert [command for command, _ in commands] == ["get", "close"]
assert test_tags(span) == {}

# Patching again, also twice, reports a page once
patch_selenium()
patch_selenium()
span, commands = visit("test")
assert [command for command, _ in commands] == ["get", "addCookie", "w3cExecuteScript", "deleteCookie", "close"]
cookie = "datadog-ci-visibility-test-execution-id"
assert commands[1][1] == {"cookie": {"name": cookie, "value": str(span.trace_id % 2**64)}}
assert commands[3][1] == {"name": cookie}
assert test_tags(span) == {
    "test.is_browser": "true",
    "test.browser.driver": "selenium",
    "test.browser.driver_version": selenium.__version__,
    "test.browser.name": "chrome",
    "test.browser.version": "120.0",
    "test.is_rum_active": "true",
}

span, commands = visit("web")
assert [command for command, _ in commands] == ["get", "close"]
assert test_tags(span) == {}

assert "ddtrace.internal.ci_visibility" not in sys.modules
assert "ddtrace.testing" not in sys.modules
"""


def test_patch_without_test_visibility(run_python_code_in_subprocess) -> None:
    """A test span of the application gets the browser data with plain patch(), without any test product."""
    env = {**os.environ, "DD_CIVISIBILITY_RUM_FLUSH_WAIT_MILLIS": "0"}
    _, err, status, _ = run_python_code_in_subprocess(_APPLICATION, env=env)
    assert status == 0, err

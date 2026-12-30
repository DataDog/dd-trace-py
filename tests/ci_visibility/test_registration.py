from ddtrace.internal import core
from ddtrace.internal.ci_visibility.recorder import CIVisibility
from ddtrace.internal.core.events.browser import BrowserClosingEvent
from ddtrace.internal.core.events.browser import BrowserPageLoadedEvent
from ddtrace.testing.internal._registration import BROWSER_SUBSCRIBERS
from tests.ci_visibility.util import _patch_dummy_writer
from tests.ci_visibility.util import set_up_mock_civisibility
from tests.utils import scoped_tracer


def test_browser_subscribers_start_with_ci_visibility_and_outlive_it() -> None:
    BROWSER_SUBSCRIBERS.unregister()
    assert not core.has_listeners(BrowserPageLoadedEvent.event_name)
    with set_up_mock_civisibility(), _patch_dummy_writer(), scoped_tracer() as tracer:
        for _ in range(2):
            CIVisibility.enable(tracer=tracer)
            CIVisibility.disable()
            assert core.has_listeners(BrowserPageLoadedEvent.event_name)
            assert core.has_listeners(BrowserClosingEvent.event_name)

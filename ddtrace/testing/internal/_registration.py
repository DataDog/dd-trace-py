"""Subscriber declarations owned by the testing products, which register them when they start."""

from ddtrace.internal.core.subscriber import SubscriberBundle


# Never unregistered: CIVisibility and the pytest plugin share it, also with nested sessions, so the end of one must not
# stop the others. The subscribers do nothing without an active test span.
BROWSER_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace.testing.internal.browser",
    subscribers=("BrowserPageLoadedSubscriber", "BrowserClosingSubscriber"),
)

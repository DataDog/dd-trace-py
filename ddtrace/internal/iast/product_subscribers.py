"""IAST-owned subscriber bundles."""

from ddtrace.internal.core.subscriber import SubscriberBundle


# Taint and report web requests. They are never unregistered: requests that are running when IAST stops still need them
# to finish.
REQUEST_SUBSCRIBERS = SubscriberBundle(
    module="ddtrace.appsec._iast._subscribers",
    subscribers=(
        "IastRequestReturnedSubscriber",
        "IastFlaskViewCallSubscriber",
        "IastFlaskRequestHandleSubscriber",
        "IastFlaskResponseBodySubscriber",
    ),
)

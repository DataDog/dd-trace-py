"""AppSec-owned bundles shared by direct and remote activation."""

from ddtrace.internal.core.subscriber import SubscriberBundle
from ddtrace.internal.settings.asm import config


# Inspect and block web requests. They are never unregistered: requests that are running when AppSec is disabled still
# need them to finish.
REQUEST_SUBSCRIBERS = (
    SubscriberBundle(
        module="ddtrace.appsec._contrib.web.subscribers",
        subscribers=(
            "AppSecRequestInspectSubscriber",
            "AppSecRequestBlockedSubscriber",
            "AppSecResponseBodySubscriber",
            "AppSecRequestReturnedSubscriber",
        ),
    ),
    SubscriberBundle(
        module="ddtrace.appsec._contrib.flask.subscribers",
        subscribers=(
            "AppSecFlaskRequestBodySubscriber",
            "AppSecFlaskViewCallSubscriber",
            "AppSecFlaskRequestHandleSubscriber",
        ),
    ),
)

EXPLOIT_PREVENTION_SUBSCRIBERS = (
    SubscriberBundle(
        module="ddtrace.appsec._contrib.dbapi.subscribers",
        subscribers=("AppSecDbApiSubscriber",),
    ),
    SubscriberBundle(
        module="ddtrace.appsec._contrib.httpx.subscribers",
        subscribers=("AppSecHttpxRequestContextSubscriber", "AppSecHttpxSingleRequestContextSubscriber"),
    ),
    SubscriberBundle(
        module="ddtrace.appsec._contrib.subprocess.subscribers",
        subscribers=("AppSecSubprocessCommandSubscriber",),
    ),
)


def register_request_subscribers() -> None:
    for bundle in REQUEST_SUBSCRIBERS:
        bundle.register()


def register() -> None:
    if config._asm_enabled and config._ep_enabled:
        for bundle in EXPLOIT_PREVENTION_SUBSCRIBERS:
            bundle.register()


def unregister() -> None:
    # These listeners inspect operations; request cleanup is owned by asm_listen().
    for bundle in EXPLOIT_PREVENTION_SUBSCRIBERS:
        bundle.unregister()

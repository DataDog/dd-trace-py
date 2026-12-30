from typing import Any
from typing import Callable

import dramatiq

from ddtrace import config
from ddtrace._trace.events import ServiceMode
from ddtrace.contrib._events.messaging import MessagingProducerEvent
from ddtrace.contrib.internal.trace_utils import ext_service
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import unwrap
from ddtrace.contrib.internal.trace_utils import wrap
from ddtrace.internal import core


def get_version() -> str:
    return str(dramatiq.__version__)


def _supported_versions() -> dict[str, str]:
    return {"dramatiq": ">=1.10.0"}


def patch() -> None:
    """
    Instrument dramatiq so any new Actor is automatically instrumented.
    """
    if getattr(dramatiq, "__datadog_patch", False):
        return
    dramatiq.__datadog_patch = True

    wrap("dramatiq", "Actor.send_with_options", _traced_send_with_options)


def unpatch() -> None:
    """
    Disconnect remove tracing capabilities from dramatiq Actors
    """
    if not getattr(dramatiq, "__datadog_patch", False):
        return
    dramatiq.__datadog_patch = False

    unwrap(dramatiq.Actor, "send_with_options")


def _traced_send_with_options(
    func: Callable[..., Any], instance: dramatiq.Actor, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> Any:
    """
    NOTE: This accounts for both the send() and send_with_options() methods,
    since send() just wraps around send_with_options() with empty options.

    In terms of expected behavior, this traces the send_with_options() calls,
    but does not reflect the actual execution time of the background task
    itself. The duration of this span is the duration of the send_with_options()
    call itself.
    """
    if not is_tracing_enabled():
        return func(*args, **kwargs)

    with core.context_with_event(
        MessagingProducerEvent(
            # dramatiq spans have no component tag and are not measured.
            component=None,
            measured=False,
            integration_config=config.dramatiq,
            messaging_operation="dramatiq.Actor.send_with_options",
            service=ext_service(None, config.dramatiq),
            service_mode=ServiceMode.RESOLVE_AFTER_START,
            tags={"actor.name": instance.actor_name, "actor.options": instance.options},
        )
    ):
        return func(*args, **kwargs)

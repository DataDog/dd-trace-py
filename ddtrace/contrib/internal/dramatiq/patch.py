from typing import Any
from typing import Callable

import dramatiq

from ddtrace import config
from ddtrace._trace.events import TracingEvent
from ddtrace._trace.late_service import context_with_late_service
from ddtrace.contrib.internal.trace_utils import ext_service
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.contrib.internal.trace_utils import unwrap
from ddtrace.contrib.internal.trace_utils import wrap
from ddtrace.ext import SpanKind
from ddtrace.ext import SpanTypes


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

    event = TracingEvent.create(
        component=config.dramatiq.integration_name,
        integration_config=config.dramatiq,
        operation_name="dramatiq.Actor.send_with_options",
        span_type=SpanTypes.WORKER,
        span_kind=SpanKind.PRODUCER,
        measured=False,
        tags={"actor.name": instance.actor_name, "actor.options": instance.options},
    )
    with context_with_late_service(event, ext_service(None, config.dramatiq)):
        return func(*args, **kwargs)

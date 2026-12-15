"""Product that publishes the global tracer's active context to the OpenTelemetry thread context.

The listeners are registered by the product lifecycle, which runs under ddtrace-run and
ddtrace.auto, rather than when ddtrace is imported, so that importing the library has no such
side effect. They must be in place before integrations are patched: the asyncio, anyio and trio
integrations only install their context-switch fallbacks when a listener exists at patch time.
Products start before the post-preload patching, so this ordering holds, except under uWSGI:
there the patching runs in the master while the products start in the workers. For that case,
registering these listeners tells the integrations to install the fallbacks they skipped (the
PYTHON_CONTEXT_SWITCH_LISTENERS_CHANGED event; each one re-checks whether it is needed).
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING
from typing import Optional

from ddtrace.internal import core
from ddtrace.internal.logger import get_logger
from ddtrace.internal.settings._config import config


if TYPE_CHECKING:
    from ddtrace.internal.opentelemetry.thread_context import _ThreadContextListeners


log = get_logger(__name__)

requires = ["tracer"]

# Kept so that stop() unregisters exactly the listeners that start() registered.
_listeners: Optional[_ThreadContextListeners] = None


def post_preload() -> None:
    pass


def enabled() -> bool:
    # Publication is implemented on Linux only.
    return sys.platform == "linux" and bool(config._otel_thread_context_enabled)


def start() -> None:
    global _listeners

    if _listeners is not None:
        return

    # ddtrace.trace stores the global tracer in the root context when it creates it. Reading it
    # from there keeps this product from depending on the tracing one. The bootstrap imports
    # ddtrace.trace before it starts the products, so the tracer is always there under ddtrace-run.
    tracer = core.root.get_item("tracer")
    if tracer is None:
        log.debug("Global tracer not created, not publishing the OpenTelemetry thread context")
        return

    from ddtrace.internal.opentelemetry.thread_context import register_otel_thread_context_listener

    _listeners = register_otel_thread_context_listener(tracer)


def restart(join: bool = False) -> None:
    # Event listeners and the context watcher are process-wide state that survives a fork.
    pass


def stop(join: bool = False) -> None:
    global _listeners

    if _listeners is None:
        return

    from ddtrace.internal.opentelemetry.thread_context import unregister_otel_thread_context_listener

    unregister_otel_thread_context_listener(_listeners)
    _listeners = None


def skip_exit() -> bool:
    # Spans can still finish during interpreter shutdown, for example in other atexit handlers.
    # Keeping the listeners until the process ends detaches their contexts instead of leaving a
    # stale record for external readers.
    return True

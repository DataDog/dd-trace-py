import asyncio
from types import FunctionType
from typing import Any
from typing import cast

from ddtrace._trace.provider import _DD_CONTEXTVAR
from ddtrace.contrib.internal.asyncio import _context_switch
from ddtrace.contrib.internal.trace_utils import is_tracing_enabled
from ddtrace.internal import core
from ddtrace.internal._context_watcher import PYTHON_CONTEXT_SWITCH_LISTENERS_CHANGED
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils import set_argument_value
from ddtrace.internal.wrapping import WrappedFunction
from ddtrace.internal.wrapping import unwrap
from ddtrace.internal.wrapping import wrap
from ddtrace.trace import tracer


def get_version() -> str:
    return ""


def _supported_versions() -> dict[str, str]:
    return {"asyncio": "*"}


def patch() -> None:
    """Patches current loop `create_task()` method to enable spawned tasks to
    parent to the base task context.
    """
    if getattr(asyncio, "_datadog_patch", False):
        return
    _context_switch.install()
    wrap(cast(FunctionType, asyncio.BaseEventLoop.create_task), _wrapped_create_task)
    setattr(asyncio, "_datadog_patch", True)


def unpatch() -> None:
    """Remove tracing from patched modules."""

    if not getattr(asyncio, "_datadog_patch", False):
        return
    unwrap(cast(WrappedFunction, asyncio.BaseEventLoop.create_task), _wrapped_create_task)
    _context_switch.uninstall()
    setattr(asyncio, "_datadog_patch", False)


def _install_when_listeners_change() -> None:
    # The OTel thread context product can register its listeners after this integration
    # was patched: uWSGI masters patch in the master process, while the products start in
    # the workers only. install() re-checks, so this is a no-op when publication is not
    # needed. Gated on the patch flag: the retry serves the patch the integration was
    # asked for, not a request of its own.
    if getattr(asyncio, "_datadog_patch", False):
        _context_switch.install()


core.on(PYTHON_CONTEXT_SWITCH_LISTENERS_CHANGED, _install_when_listeners_change)


def _wrapped_create_task(wrapped: FunctionType, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """This function ensures the current active trace context is propagated to scheduled tasks.
    By default the trace context is propagated when a task is executed and NOT when it is created.
    """
    if not is_tracing_enabled():
        return wrapped(*args, **kwargs)

    # Get current trace context
    task_data: dict[str, Any] = {}
    core.dispatch("asyncio.create_task", (task_data,))

    dd_active = tracer.current_trace_context()
    task_context = kwargs.get("context")
    if task_context is not None:
        # AIDEV-NOTE: create_task(context=...) must use the Datadog context from
        # the supplied contextvars.Context, not the caller's current context.
        task_active = task_context.get(_DD_CONTEXTVAR)
        dd_active = task_active.context if hasattr(task_active, "context") else task_active
    # Only wrap the coroutine if we have an active trace context
    if not dd_active:
        return wrapped(*args, **kwargs)

    # Get the coroutine
    coro = get_argument_value(args, kwargs, 1, "coro")
    if not asyncio.iscoroutine(coro):
        return wrapped(*args, **kwargs)

    # Wrap the coroutine and ensure the current trace context is propagated
    async def traced_coro(*args_c: Any, **kwargs_c: Any) -> Any:
        if dd_active != tracer.current_trace_context():
            tracer.context_provider.activate(dd_active)
        core.dispatch("asyncio.execute_task", (task_data,))
        return await coro

    # DEV: try to persist the original function name (useful for debugging)
    tc = traced_coro()
    if hasattr(coro, "__name__"):
        tc.__name__ = coro.__name__
    if hasattr(coro, "__qualname__"):
        tc.__qualname__ = coro.__qualname__
    args, kwargs = set_argument_value(args, kwargs, 1, "coro", tc)

    return wrapped(*args, **kwargs)

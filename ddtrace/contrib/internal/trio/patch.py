"""Publish context switches around Trio task and thread boundaries.

The instrumentation has three paths. A run-scoped Instrument publishes task ContextVars at every scheduler
transition. The to_thread wrapper publishes the copied ContextVars while a worker executes. The
from_thread wrappers publish the copied ContextVars while a worker callback executes back in Trio.
"""

from contextvars import Context
from functools import partial
from functools import update_wrapper
from importlib.metadata import version
from typing import Any
from typing import Callable
from typing import cast

import trio
import trio.abc
import trio.from_thread
import trio.lowlevel
import trio.to_thread

from ddtrace.internal import core
from ddtrace.internal._context_watcher import PYTHON_CONTEXT_SWITCH_EVENT
from ddtrace.internal._context_watcher import PYTHON_CONTEXT_SWITCH_LISTENERS_CHANGED
from ddtrace.internal._context_watcher import context_switches_require_fallback
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils import set_argument_value
from ddtrace.internal.wrapping import unwrap
from ddtrace.internal.wrapping import wrap


def get_version() -> str:
    return version("trio")


def _supported_versions() -> dict[str, str]:
    return {"trio": ">=0.21.0"}


class _ContextSwitchInstrument(trio.abc.Instrument):  # type: ignore[misc]
    """Publish the ContextVar state around each Trio task step."""

    def before_task_step(self, task: trio.lowlevel.Task) -> None:
        # Instruments run before Trio enters task.context, so publish from that task's Context.
        if core.has_listeners(PYTHON_CONTEXT_SWITCH_EVENT):
            task.context.copy().run(core.dispatch, PYTHON_CONTEXT_SWITCH_EVENT)

    def after_task_step(self, task: trio.lowlevel.Task) -> None:
        # Trio has restored the run-loop context after the task yielded.
        if core.has_listeners(PYTHON_CONTEXT_SWITCH_EVENT):
            core.dispatch(PYTHON_CONTEXT_SWITCH_EVENT)


# Whether patch() was called, independently of whether it wrapped anything: the OTel thread
# context product can register its listeners only after this integration was patched (uWSGI
# masters patch before the products start in the workers), and the retry it triggers then must
# honor the original request even though patch() skipped.
_patch_requested = False


def patch() -> None:
    """Patch Trio only when the native context watcher cannot observe its switches."""
    global _patch_requested
    _patch_requested = True
    if getattr(trio, "_datadog_patch", False) or not context_switches_require_fallback():
        return

    wrap(trio.run, _wrapped_run)
    wrap(trio.lowlevel.start_guest_run, _wrapped_run)
    wrap(trio.to_thread.run_sync, _wrapped_run_sync)
    wrap(trio.from_thread.run, _wrapped_from_thread_run)
    wrap(trio.from_thread.run_sync, _wrapped_from_thread_run_sync)
    trio._datadog_patch = True


def unpatch() -> None:
    global _patch_requested
    _patch_requested = False
    """Remove Trio context-switch instrumentation for subsequently started runs."""
    if not getattr(trio, "_datadog_patch", False):
        return

    unwrap(trio.run, _wrapped_run)
    unwrap(trio.lowlevel.start_guest_run, _wrapped_run)
    unwrap(trio.to_thread.run_sync, _wrapped_run_sync)
    unwrap(trio.from_thread.run, _wrapped_from_thread_run)
    unwrap(trio.from_thread.run_sync, _wrapped_from_thread_run_sync)
    trio._datadog_patch = False


def _wrapped_run(wrapped: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """Add the context instrument without replacing caller-provided instruments."""
    instruments = get_argument_value(args, kwargs, len(args), "instruments", optional=True) or ()
    args, kwargs = set_argument_value(
        args, kwargs, len(args), "instruments", (*instruments, _ContextSwitchInstrument()), override_unset=True
    )
    return wrapped(*args, **kwargs)


def _run_with_context_switches(func: Callable[..., Any], *args: Any) -> Any:
    """Publish the copied worker context and clear native thread state on exit."""
    if core.has_listeners(PYTHON_CONTEXT_SWITCH_EVENT):
        core.dispatch(PYTHON_CONTEXT_SWITCH_EVENT)
    try:
        return func(*args)
    finally:
        if core.has_listeners(PYTHON_CONTEXT_SWITCH_EVENT):
            Context().run(core.dispatch, PYTHON_CONTEXT_SWITCH_EVENT)


async def _run_async_with_context_switches(func: Callable[..., Any], *args: Any) -> Any:
    """Publish context until the callback's result has been awaited."""
    if core.has_listeners(PYTHON_CONTEXT_SWITCH_EVENT):
        core.dispatch(PYTHON_CONTEXT_SWITCH_EVENT)
    try:
        return await func(*args)
    finally:
        if core.has_listeners(PYTHON_CONTEXT_SWITCH_EVENT):
            Context().run(core.dispatch, PYTHON_CONTEXT_SWITCH_EVENT)


def _wrapped_run_sync(wrapped: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """Publish direct Trio worker boundaries."""
    sync_fn = cast(Callable[..., Any], get_argument_value(args, kwargs, 0, "sync_fn"))
    wrapped_sync_fn = update_wrapper(partial(_run_with_context_switches, sync_fn), sync_fn)
    args, kwargs = set_argument_value(args, kwargs, 0, "sync_fn", wrapped_sync_fn)
    return wrapped(*args, **kwargs)


def _wrapped_from_thread_run(wrapped: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """Publish callback boundaries for asynchronous Trio re-entry."""
    afn = cast(Callable[..., Any], get_argument_value(args, kwargs, 0, "afn"))
    wrapped_afn = update_wrapper(partial(_run_async_with_context_switches, afn), afn)
    args, kwargs = set_argument_value(args, kwargs, 0, "afn", wrapped_afn)
    return wrapped(*args, **kwargs)


def _wrapped_from_thread_run_sync(wrapped: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """Publish callback boundaries for synchronous Trio re-entry."""
    fn = cast(Callable[..., Any], get_argument_value(args, kwargs, 0, "fn"))
    wrapped_fn = update_wrapper(partial(_run_with_context_switches, fn), fn)
    args, kwargs = set_argument_value(args, kwargs, 0, "fn", wrapped_fn)
    return wrapped(*args, **kwargs)


def _patch_when_listeners_change() -> None:
    # This integration patches only to publish context switches, so patch() skipped when
    # no listener existed. uWSGI masters patch before the OTel thread context product
    # starts in the workers; retry then. patch() re-checks, so this is a no-op when
    # publication is still not needed. Gated on _patch_requested: the retry serves the
    # patch the application was given, not a request of its own.
    if _patch_requested:
        patch()


core.on(PYTHON_CONTEXT_SWITCH_LISTENERS_CHANGED, _patch_when_listeners_change)

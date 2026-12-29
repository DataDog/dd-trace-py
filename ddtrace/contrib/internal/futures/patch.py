import sys
from types import FunctionType
from types import ModuleType
from typing import cast

from ddtrace.internal.wrapping import WrappedFunction
from ddtrace.internal.wrapping import unwrap as _u
from ddtrace.internal.wrapping import wrap as _w

from .threading import _wrap_submit


def get_version() -> str:
    return ""


def _supported_versions() -> dict[str, str]:
    return {"concurrent.futures.thread": "*"}


def patch() -> None:
    """Enables Context Propagation between threads"""
    try:
        # Ensure that we get hold of the reloaded module if module cleanup was
        # performed.
        thread: ModuleType = sys.modules["concurrent.futures.thread"]
    except KeyError:
        import concurrent.futures.thread as imported_thread

        thread = imported_thread

    if getattr(thread, "__datadog_patch", False):
        return
    setattr(thread, "__datadog_patch", True)

    _w(cast(FunctionType, thread.ThreadPoolExecutor.submit), _wrap_submit)


def unpatch() -> None:
    """Disables Context Propagation between threads"""
    try:
        # Ensure that we get hold of the reloaded module if module cleanup was
        # performed.
        thread = sys.modules["concurrent.futures.thread"]
    except KeyError:
        return

    if not getattr(thread, "__datadog_patch", False):
        return
    setattr(thread, "__datadog_patch", False)

    _u(cast(WrappedFunction, thread.ThreadPoolExecutor.submit), _wrap_submit)

"""Publish context switches around AnyIO worker-thread callables."""

from contextvars import Context
from functools import partial
from importlib.metadata import version
import sys
from typing import Any
from typing import Callable
from typing import Optional
from typing import cast

import anyio
import anyio.to_thread


# AnyIO 4.12+ exposes this helper and makes sniffio optional. Older supported versions (3.4–4.11)
# lack it but depend on sniffio, so use its equivalent API there. If either import breaks, backend
# detection must not prevent the integration from loading; returning None keeps AnyIO as the owner.
try:
    from anyio._core._eventloop import current_async_library
except ImportError:
    try:
        import sniffio
    except ImportError:
        from ddtrace.internal.logger import get_logger

        # Module import runs once, so this reports the degraded detection at startup only.
        get_logger(__name__).debug(
            "Neither anyio nor sniffio exposes current_async_library; AnyIO keeps worker-thread ownership"
        )

        def current_async_library() -> Optional[str]:
            return None

    else:

        def current_async_library() -> Optional[str]:
            try:
                return sniffio.current_async_library()  # type: ignore[no-any-return]
            except sniffio.AsyncLibraryNotFoundError:
                return None


from ddtrace.internal import core
from ddtrace.internal._context_watcher import PYTHON_CONTEXT_SWITCH_EVENT
from ddtrace.internal._context_watcher import PYTHON_CONTEXT_SWITCH_LISTENERS_CHANGED
from ddtrace.internal._context_watcher import context_switches_require_fallback
from ddtrace.internal.utils import get_argument_value
from ddtrace.internal.utils import set_argument_value
from ddtrace.internal.wrapping import unwrap
from ddtrace.internal.wrapping import wrap


def get_version() -> str:
    return version("anyio")


def _supported_versions() -> dict[str, str]:
    return {"anyio": ">=3.4.0"}


# Whether patch() was called, independently of whether it wrapped anything: the OTel thread
# context product can register its listeners only after this integration was patched (uWSGI
# masters patch before the products start in the workers), and the retry it triggers then must
# honor the original request even though patch() skipped.
_patch_requested = False


def patch() -> None:
    """Patch AnyIO worker calls when the native context watcher is unavailable."""
    global _patch_requested
    _patch_requested = True
    if getattr(anyio, "_datadog_patch", False) or not context_switches_require_fallback():
        return

    wrap(anyio.to_thread.run_sync, _wrapped_run_sync)
    anyio._datadog_patch = True


def unpatch() -> None:
    """Remove AnyIO worker-call instrumentation."""
    global _patch_requested
    _patch_requested = False
    if not getattr(anyio, "_datadog_patch", False):
        return

    unwrap(anyio.to_thread.run_sync, _wrapped_run_sync)
    anyio._datadog_patch = False


def _run_with_context_switches(func: Callable[..., Any], *args: Any) -> Any:
    """Publish the copied worker context and the empty context restored afterwards."""
    core.dispatch(PYTHON_CONTEXT_SWITCH_EVENT)
    try:
        return func(*args)
    finally:
        Context().run(core.dispatch, PYTHON_CONTEXT_SWITCH_EVENT)


def _wrapped_run_sync(wrapped: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """Publish worker transitions unless the active Trio integration owns the boundary."""
    trio_module = sys.modules.get("trio")
    if current_async_library() == "trio" and getattr(trio_module, "_datadog_patch", False):
        return wrapped(*args, **kwargs)

    func = cast(Callable[..., Any], get_argument_value(args, kwargs, 0, "func"))
    args, kwargs = set_argument_value(args, kwargs, 0, "func", partial(_run_with_context_switches, func))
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

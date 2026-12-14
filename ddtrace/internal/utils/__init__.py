from functools import partial
import sys
from typing import Any
from typing import Optional
from typing import Protocol
from typing import Union
from typing import cast

# Extracted to ddtrace-internal; re-exported for this package's importers.
from _ddtrace_internal.utils import ArgumentError as ArgumentError
from _ddtrace_internal.utils import get_argument_value as get_argument_value
from _ddtrace_internal.utils import set_argument_value as set_argument_value


def _has_legacy_coroutine_marker(obj: Any) -> bool:
    marker = getattr(obj, "_is_coroutine", None)
    if marker is None:
        return False
    if marker is True:
        return True
    active_asyncio = sys.modules.get("asyncio")
    if active_asyncio is None:
        try:
            import asyncio as active_asyncio
        except ImportError:
            return False
    legacy_marker = getattr(getattr(active_asyncio, "coroutines", None), "_is_coroutine", None)
    return legacy_marker is not None and marker is legacy_marker


def iscoroutinefunction(func: Any) -> bool:
    """Return True if func is a coroutine function or legacy-marked coroutine callable.

    Non-deprecated compatibility predicate that avoids asyncio.iscoroutinefunction's
    DeprecationWarning on Python 3.12+ while preserving recognition of legacy
    _is_coroutine markers on Python 3.9-3.11 and resolving active stdlib modules after
    bootstrap unloading.
    """
    if _has_legacy_coroutine_marker(func):
        return True

    active_inspect = sys.modules.get("inspect")
    if active_inspect is None:
        import inspect as active_inspect

    while True:
        if active_inspect.ismethod(func):
            func = func.__func__
        elif isinstance(func, partial) and not hasattr(func, "_is_coroutine"):
            func = func.func
        else:
            break

    if active_inspect.iscoroutinefunction(func):
        return True
    return _has_legacy_coroutine_marker(func)


def _get_metas_to_propagate(context: Any) -> list[tuple[str, str]]:
    if context is None:
        return []
    # Snapshot items to avoid "dictionary changed size during iteration" when
    # context._meta is mutated by another thread (e.g. tracer.sample()). See #16523.
    items = list(context._meta.items())
    return [(k, v) for k, v in items if isinstance(k, str) and k.startswith("_dd.p.")]


class Block_config(Protocol):
    block_id: str
    grpc_status_code: int
    status_code: int
    type: str
    location: str
    content_type: str

    def get(self, key: str, default: Any = None) -> Union[str, int]: ...

    def __getitem__(self, key: str) -> Optional[Union[str, int]]: ...

    def __contains__(self, key: str) -> bool: ...


def get_blocked() -> Optional[Block_config]:
    # local import to avoid circular dependency
    from ddtrace.internal import core

    res = core.dispatch_with_results("asm.get_blocked")  # ast-grep-ignore: core-dispatch-with-results
    if res and res.block_config:
        return cast(Block_config, res.block_config.value)
    return None


def set_blocked(block_settings: Optional[dict[str, Any]] = None) -> None:
    # local imports to avoid circular dependency
    from ddtrace.internal import core
    from ddtrace.internal.constants import STATUS_403_TYPE_AUTO

    core.dispatch("asm.set_blocked", (block_settings or STATUS_403_TYPE_AUTO,))


def _human_size(nbytes: float) -> str:
    """Return a human-readable size."""
    i = 0
    suffixes = ["B", "KB", "MB", "GB", "TB"]
    while nbytes >= 1000 and i < len(suffixes) - 1:
        nbytes /= 1000.0
        i += 1
    f = ("%.2f" % nbytes).rstrip("0").rstrip(".")
    return "%s%s" % (f, suffixes[i])

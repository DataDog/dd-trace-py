from functools import partial
from functools import singledispatchmethod
import ipaddress
import sys
from types import TracebackType
from typing import Any
from typing import Optional
from typing import Union

import wrapt


__all__ = [
    "maybe_stringify",
    "MAX_PY",
    "NEXT_MAX_PY",
    "NEXT_PY_UNSUPPORTED_MSG",
    "PYTHON_VERSION_INFO",
    "is_at_least_py",
    "is_at_most_py",
    "is_supported_python_version",
    "iscoroutinefunction",
]

PYTHON_VERSION_INFO = sys.version_info

# Last officially supported CPython. Matches requires-python <3.16.
MAX_PY: tuple[int, int] = (3, 15)

# Next CPython: packaging exclusive ceiling and wrap-live inclusive ceiling.
# wrap() / lazy are live through NEXT_MAX_PY (`is_supported_python_version()`); 3.17 dies.
NEXT_MAX_PY: tuple[int, int] = (3, 16)

NEXT_PY_UNSUPPORTED_MSG: str = (
    f"This version of CPython is not supported yet: {sys.version_info[0]}.{sys.version_info[1]}"
)


def is_at_least_py(major: int, minor: int, version: Optional[tuple[int, ...]] = None) -> bool:
    """True if version is at or past (major, minor).

    Feature gates pass literals (`is_at_least_py(3, 15)`), not NEXT_MAX_PY.
    """
    resolved: tuple[int, ...] = version or PYTHON_VERSION_INFO[:2]
    return resolved[:2] >= (major, minor)


def is_at_most_py(major: int, minor: int, version: Optional[tuple[int, ...]] = None) -> bool:
    """True if version is at or below (major, minor) inclusive.

    Exclusive `< (3, 13)` is `is_at_most_py(3, 12)`, not `is_at_most_py(3, 13)`.
    Official packaging support is `is_at_most_py(*MAX_PY)`. The rolling runtime
    ceiling is `is_supported_python_version()`. Feature gates stay
    `is_at_least_py(3, 15)` literals, not these constants.
    """
    resolved: tuple[int, ...] = version or PYTHON_VERSION_INFO[:2]
    return resolved[:2] <= (major, minor)


def is_supported_python_version(version: Optional[tuple[int, ...]] = None) -> bool:
    """True if version is within the rolling runtime compatibility ceiling.

    Encapsulates ``PYTHON_VERSION_INFO[:2] <= NEXT_MAX_PY``. This is the
    inclusive runtime ceiling (wrap/lazy live through the next CPython under
    development), not the packaging/official support range represented by
    ``MAX_PY`` / ``requires-python``.
    """
    resolved: tuple[int, ...] = version or PYTHON_VERSION_INFO[:2]
    return resolved[:2] <= NEXT_MAX_PY


def ensure_text(s, encoding="utf-8", errors="ignore") -> str:
    if isinstance(s, str):
        return s
    if isinstance(s, bytes):
        return s.decode(encoding, errors)
    raise TypeError("Expected str or bytes but received %r" % (s.__class__))


def ensure_binary(s, encoding="utf-8", errors="ignore") -> bytes:
    if isinstance(s, bytes):
        return s
    if not isinstance(s, str):
        raise TypeError("Expected str or bytes but received %r" % (s.__class__))
    return s.encode(encoding, errors)


NumericType = Union[int, float]


def is_integer(obj: Any) -> bool:
    """Helper to determine if the provided ``obj`` is an integer type or not"""
    # DEV: We have to make sure it is an integer and not a boolean
    # >>> type(True)
    # <class 'bool'>
    # >>> isinstance(True, int)
    # True
    return isinstance(obj, int) and not isinstance(obj, bool)


def maybe_stringify(obj: Any) -> Optional[str]:
    if obj is not None:
        return str(obj)
    return None


ExcInfoType = Union[tuple[type[BaseException], BaseException, Optional[TracebackType]], tuple[None, None, None]]

# Sentinel value to represent "no exception"
NO_EXCEPTION: ExcInfoType = (None, None, None)


def is_valid_ip(ip: str) -> bool:
    try:
        # try parsing the IP address
        ipaddress.ip_address(str(ip))
        return True
    except Exception:
        return False


def ip_is_global(ip: str) -> bool:
    """
    is_global is Python 3+ only. This could raise a ValueError if the IP is not valid.
    """
    parsed_ip = ipaddress.ip_address(str(ip))

    return parsed_ip.is_global


# This fix was implemented in 3.9.8
# https://github.com/python/cpython/issues/83860
def _singledispatchmethod_register(self: Any, cls: Any, method: Any = None) -> Any:
    # Like CPython >= 3.9.8: only classmethod/staticmethod instances get
    # annotations from __func__. hasattr catches the types too (member_descriptor)
    # and blew up Symbol Database's @register(classmethod) on Python < 3.9.8.
    if isinstance(cls, (staticmethod, classmethod)):
        cls.__annotations__ = getattr(cls.__func__, "__annotations__", {})
    return self.dispatcher.register(cls, func=method)


if PYTHON_VERSION_INFO < (3, 9, 8):
    singledispatchmethod.register = _singledispatchmethod_register  # type: ignore[method-assign]


def __getattr__(name: str) -> Any:
    # These attributes are expensive to pre-compute, so we make them lazy
    if name == "PYTHON_VERSION":
        from platform import python_version

        globals()[name] = python_version()

    elif name == "PYTHON_INTERPRETER":
        from platform import python_implementation

        globals()[name] = python_implementation()

    try:
        return globals()[name]
    except KeyError:
        raise AttributeError(f"module '{__name__}' has no attribute '{name}'")


if hasattr(wrapt, "BaseObjectProxy"):
    # This must be used for wrapt version >= 2.0.0
    wrapt_class: type = wrapt.BaseObjectProxy
else:
    wrapt_class = wrapt.ObjectProxy


def is_wrapted(o: object) -> bool:
    return isinstance(o, wrapt_class)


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

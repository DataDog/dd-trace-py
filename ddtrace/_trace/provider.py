from typing import Union

from ddtrace._trace.context import Context
from ddtrace._trace.span import Span
from ddtrace.internal.native._native import DefaultContextProvider
from ddtrace.internal.native._native import _BaseContextProvider as _BaseContextProvider
from ddtrace.internal.utils.deprecations import deprecate


ActiveTrace = Union[Span, Context]


def __getattr__(name: str) -> type[_BaseContextProvider]:
    if name == "BaseContextProvider":
        deprecate(
            prefix="ddtrace._trace.provider.BaseContextProvider is deprecated",
            message="Custom context providers will no longer be supported.",
            removal_version="?",
        )
        return _BaseContextProvider
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "BaseContextProvider",  # noqa: F822 - deprecated export resolved by __getattr__
    "DefaultContextProvider",
]

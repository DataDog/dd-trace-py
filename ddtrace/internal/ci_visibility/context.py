import typing as t

from ddtrace.internal import core
from ddtrace.internal.core import Product
from ddtrace.internal.native._native import Context
from ddtrace.internal.native._native import DefaultContextProvider
from ddtrace.internal.native._native import SpanData


ContextTypeValue = t.Optional[t.Union[Context, SpanData]]


class CIContextProvider(DefaultContextProvider):
    """Context provider that retrieves contexts from a context variable.

    It is suitable for synchronous programming and for asynchronous executors
    that support contextvars.
    """

    def __init__(self) -> None:
        super(DefaultContextProvider, self).__init__()
        core.set_current_value(Product.CI_VISIBILITY, None)

    def _has_active_context(self) -> bool:
        """Returns whether there is an active context in the current execution."""
        ctx = core.get_current_value(Product.CI_VISIBILITY)
        return ctx is not None

    def activate(self, ctx: ContextTypeValue) -> None:
        """Makes the given context active in the current execution."""
        core.set_current_value(Product.CI_VISIBILITY, ctx)
        # Notify listeners without changing the default provider's APM ContextVar.
        super(DefaultContextProvider, self).activate(t.cast(t.Any, ctx))

    def active(self) -> t.Optional[t.Any]:
        """Returns the active span or context for the current execution."""
        item = core.get_current_value(Product.CI_VISIBILITY)
        if isinstance(item, SpanData):
            return self._update_active(t.cast(t.Any, item))
        return item

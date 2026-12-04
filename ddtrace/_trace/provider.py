from contextvars import Token
from types import TracebackType
from typing import Optional
from typing import Union

from ddtrace._trace.context import Context
from ddtrace._trace.span import Span
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native._native import DD_CONTEXTVAR as _DD_CONTEXTVAR
from ddtrace.internal.native._native import BaseContextProvider
from ddtrace.internal.native._native import DefaultContextProvider


ActiveTrace = Union[Span, Context]
log = get_logger(__name__)


class _ContextScope:
    """Restore the provider state owned by one operation, independently of span completion."""

    def __init__(self, provider: BaseContextProvider) -> None:
        self.provider = provider
        self._previous = provider.active()
        self._token: Optional[Token[Optional[ActiveTrace]]] = _DD_CONTEXTVAR.set(self._previous)

    def __enter__(self) -> "_ContextScope":
        return self

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        self.close()

    def close(self) -> None:
        if self._token is None:
            return
        try:
            _DD_CONTEXTVAR.reset(self._token)
        except ValueError:
            log.debug("Context scope closed outside its original execution context", exc_info=True)
            return
        self._token = None
        self.provider.activate(self._previous)


__all__ = [
    "BaseContextProvider",
    "DefaultContextProvider",
    "_DD_CONTEXTVAR",
]

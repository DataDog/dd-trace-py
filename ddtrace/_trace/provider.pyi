from abc import abstractmethod
import contextvars
from typing import Any
from typing import Optional
from typing import Union

from ddtrace._trace.context import Context
from ddtrace._trace.span import Span
from ddtrace.internal.core._execution_context import Product
from ddtrace.internal.native._native import BaseContextProvider as _NativeBaseContextProvider
from ddtrace.internal.native._native import DefaultContextProvider as _NativeDefaultContextProvider

ActiveTrace = Union[Span, Context]
_DD_CONTEXTVAR: contextvars.ContextVar[Optional[ActiveTrace]]

# The native package only knows SpanData. The tracer activates the Python Span subclass.
class BaseContextProvider(_NativeBaseContextProvider):
    @abstractmethod
    def active(self) -> Optional[ActiveTrace]: ...
    def __call__(self, *args: Any, **kwargs: Any) -> Optional[ActiveTrace]: ...

class DefaultContextProvider(BaseContextProvider, _NativeDefaultContextProvider):
    def active(self) -> Optional[ActiveTrace]: ...

class ProductContextProvider(BaseContextProvider):
    def __init__(self, product: Product) -> None: ...
    def _has_active_context(self) -> bool: ...
    def active(self) -> Optional[ActiveTrace]: ...

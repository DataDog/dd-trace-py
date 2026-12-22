from typing import Optional
from typing import Union
from typing import cast

from ddtrace._trace.context import Context
from ddtrace._trace.span import Span
from ddtrace.internal.core._execution_context import Product
from ddtrace.internal.core._execution_context import get_current_value
from ddtrace.internal.core._execution_context import resolve_active_context
from ddtrace.internal.core._execution_context import set_current_value
from ddtrace.internal.native._native import DD_CONTEXTVAR as _DD_CONTEXTVAR
from ddtrace.internal.native._native import BaseContextProvider
from ddtrace.internal.native._native import DefaultContextProvider
from ddtrace.internal.native._native import SpanData


ActiveTrace = Union[Span, Context]
NativeActiveTrace = Union[SpanData, Context]


class ProductContextProvider(BaseContextProvider):
    def __new__(cls, product: Product) -> "ProductContextProvider":
        return super().__new__(cls)

    def __init__(self, product: Product) -> None:
        super().__init__()
        self._product = product

    def _has_active_context(self) -> bool:
        return get_current_value(self._product) is not None

    def activate(self, ctx: Optional[NativeActiveTrace]) -> None:
        set_current_value(self._product, ctx)
        super().activate(ctx)

    def active(self) -> Optional[NativeActiveTrace]:
        current = get_current_value(self._product)
        active = cast(Optional[NativeActiveTrace], resolve_active_context(current))
        if active is not current:
            self.activate(active)
        return active


__all__ = [
    "BaseContextProvider",
    "DefaultContextProvider",
    "ProductContextProvider",
    "_DD_CONTEXTVAR",
]

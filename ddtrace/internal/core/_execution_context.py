import contextvars
from enum import Enum
from typing import Any
from typing import Optional

from ddtrace.internal.native._native import DD_CONTEXTVAR
from ddtrace.internal.native._native import Context
from ddtrace.internal.native._native import SpanData


class Product(Enum):
    APM = "apm"
    CI_VISIBILITY = "ci_visibility"
    LLMOBS = "llmobs"


_CI_VISIBILITY_CONTEXTVAR: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "datadog_civisibility_contextvar", default=None
)
_LLMOBS_CONTEXTVAR: contextvars.ContextVar[Any] = contextvars.ContextVar("datadog_llmobs_contextvar", default=None)
_PRODUCT_CONTEXTVARS = {
    Product.APM: DD_CONTEXTVAR,
    Product.CI_VISIBILITY: _CI_VISIBILITY_CONTEXTVAR,
    Product.LLMOBS: _LLMOBS_CONTEXTVAR,
}


def get_current_value(product: Product, default: Any = None) -> Any:
    return _PRODUCT_CONTEXTVARS[product].get(default)


def set_current_value(product: Product, value: Any) -> contextvars.Token[Any]:
    return _PRODUCT_CONTEXTVARS[product].set(value)


def reset_current_value(product: Product, token: contextvars.Token[Any]) -> None:
    _PRODUCT_CONTEXTVARS[product].reset(token)


def resolve_active_context(current: Any, span_type: Optional[str] = None) -> Any:
    first = True
    while isinstance(current, SpanData):
        if current.duration_ns is None and (first or span_type is None or current.span_type == span_type):
            return current
        parent = current._parent
        if parent is None and span_type is None:
            parent_context = current._parent_context
            if isinstance(parent_context, Context) and parent_context._reactivate:
                return parent_context
        current = parent
        first = False
    return current

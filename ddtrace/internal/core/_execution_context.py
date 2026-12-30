import contextvars
from enum import Enum
from typing import Any
from typing import Optional

from ddtrace.internal.native._native import DD_CONTEXTVAR
from ddtrace.internal.native._native import DefaultContextProvider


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


def _create_context_provider(
    product: Product,
    *,
    ancestor_span_type: Optional[str] = None,
    reactivate_parent_context: bool = True,
) -> DefaultContextProvider:
    set_current_value(product, None)
    return DefaultContextProvider(
        context_var=_PRODUCT_CONTEXTVARS[product],
        ancestor_span_type=ancestor_span_type,
        reactivate_parent_context=reactivate_parent_context,
    )


def get_current_value(product: Product) -> Any:
    return _PRODUCT_CONTEXTVARS[product].get()


def set_current_value(product: Product, value: Any) -> contextvars.Token[Any]:
    return _PRODUCT_CONTEXTVARS[product].set(value)


def reset_current_value(product: Product, token: contextvars.Token[Any]) -> None:
    _PRODUCT_CONTEXTVARS[product].reset(token)

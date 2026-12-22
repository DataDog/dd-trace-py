from typing import Optional
from typing import Union
from typing import cast

from ddtrace.internal import core
from ddtrace.internal.native._native import SpanData
from ddtrace.trace import BaseContextProvider
from ddtrace.trace import Context
from ddtrace.trace import Span


ActiveTrace = Union[Span, Context]


class CIContextProvider(BaseContextProvider):
    def _has_active_context(self) -> bool:
        return core.get_current_value(core.Product.CI_VISIBILITY) is not None

    def activate(self, ctx: Optional[Union[SpanData, Context]]) -> None:
        core.set_current_value(core.Product.CI_VISIBILITY, ctx)
        super().activate(ctx)

    def active(self) -> Optional[ActiveTrace]:
        current = core.get_current_value(core.Product.CI_VISIBILITY)
        active = cast(Optional[ActiveTrace], core.resolve_active_context(current))
        if active is not current:
            self.activate(active)
        return active

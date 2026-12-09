from contextvars import ContextVar
from contextvars import Token
from dataclasses import dataclass
from typing import Any
from typing import Optional
from typing import Protocol
from typing import Union
from typing import cast

from opentelemetry.context.context import Context

from ddtrace.internal.native._native import DD_CONTEXTVAR
from ddtrace.internal.native._native import Context as NativeContext
from ddtrace.internal.native._native import DefaultContextProvider
from ddtrace.internal.native._native import SpanData


ActiveTrace = Optional[Union[NativeContext, SpanData]]


class ContextBridge(Protocol):
    def provider(self, scope: ContextVar[ActiveTrace]) -> Any: ...

    def to_native(self, context: Context) -> ActiveTrace: ...

    def from_native(self, active: ActiveTrace, base: Context) -> Context: ...


@dataclass(frozen=True)
class ScopeToken:
    context: Token[Context]
    scope: Token[ActiveTrace]
    native: Token[Any]
    provider: Any


class ScopedContextProvider(DefaultContextProvider):
    def __new__(cls, scope: ContextVar[ActiveTrace]) -> "ScopedContextProvider":
        return super().__new__(cls)

    def __init__(self, scope: ContextVar[ActiveTrace]) -> None:
        self._scope = scope

    def _update_active(self, span: Any) -> Any:
        original = span
        scope = self._scope.get()
        while isinstance(span, SpanData) and span.finished and span is not scope:
            parent_context = span._parent_context
            if span._parent is None and parent_context is scope:
                span = scope
                break
            if span._parent is None and parent_context is not None and parent_context._reactivate:
                span = parent_context
                break
            span = span._parent
        if span is not original:
            self.activate(span)
        return span


class ScopedRuntimeContext:
    """Keep the complete OTel Context and project its span into native tracing."""

    bridge: Optional[ContextBridge] = None

    def __init__(self) -> None:
        self._current: ContextVar[Context] = ContextVar("dd_otel_context", default=Context())
        self._scope: ContextVar[ActiveTrace] = ContextVar("dd_otel_scope", default=None)

    def attach(self, context: Context) -> ScopeToken:
        bridge = self.bridge
        provider = bridge.provider(self._scope) if bridge is not None else None
        active = bridge.to_native(context) if bridge is not None else None
        native_token = DD_CONTEXTVAR.set(cast(Any, active))
        context_token = self._current.set(context)
        scope_token = self._scope.set(active)
        if provider is not None:
            provider.activate(active)
        return ScopeToken(context_token, scope_token, native_token, provider)

    def detach(self, token: ScopeToken) -> None:
        self._current.reset(token.context)
        self._scope.reset(token.scope)
        DD_CONTEXTVAR.reset(token.native)
        if token.provider is not None:
            token.provider.activate(DD_CONTEXTVAR.get())

    def get_current(self) -> Context:
        context = self._current.get()
        bridge = self.bridge
        if bridge is None:
            return context
        provider = bridge.provider(self._scope)
        if provider is None:
            return context
        active = provider.active()
        if active is self._scope.get():
            return context
        return bridge.from_native(active, context)

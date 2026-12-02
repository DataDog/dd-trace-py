from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from typing import Optional
from typing import Protocol
from typing import Union
from typing import cast

from opentelemetry.context.context import Context

from ddtrace.internal.native._native import Context as NativeContext
from ddtrace.internal.native._native import DefaultContextProvider
from ddtrace.internal.native._native import ExecutionContextToken
from ddtrace.internal.native._native import ExecutionContextVar
from ddtrace.internal.native._native import SpanData


ActiveTrace = Optional[Union[NativeContext, SpanData]]


class ContextBridge(Protocol):
    def provider(self, scope: Optional[Callable[[], ActiveTrace]] = None) -> Any: ...

    def to_native(self, context: Context) -> ActiveTrace: ...

    def from_native(self, active: ActiveTrace, base: Context) -> Context: ...


@dataclass(frozen=True)
class AttachedScope:
    context: Context
    native: ActiveTrace


@dataclass(frozen=True)
class ScopeToken:
    binding: ExecutionContextToken
    provider: Any
    previous: ActiveTrace


class ScopedContextProvider(DefaultContextProvider):
    def __new__(cls, scope: Callable[[], ActiveTrace]) -> "ScopedContextProvider":
        return super().__new__(cls)

    def __init__(self, scope: Callable[[], ActiveTrace]) -> None:
        self._scope = scope

    def _update_active(self, span: Any) -> Any:
        original = span
        scope = self._scope()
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
    """Expose an OTel scope through the shared execution-state binding."""

    bridge: Optional[ContextBridge] = None

    def __init__(self) -> None:
        self._attached = ExecutionContextVar("dd_otel_context", default=AttachedScope(Context(), None))

    def attached_context(self) -> Context:
        return self._attached.get().context

    def _native_scope(self) -> ActiveTrace:
        return self._attached.get().native

    def attach(self, context: Context) -> ScopeToken:
        bridge = self.bridge
        provider = bridge.provider(self._native_scope) if bridge is not None else None
        previous = provider.active() if provider is not None else None
        active = bridge.to_native(context) if bridge is not None else None
        token = self._attached.set(AttachedScope(context, active))
        if provider is not None:
            try:
                provider.activate(active)
            except BaseException:
                token.restore()
                provider.activate(previous)
                raise
        return ScopeToken(token, provider, previous)

    def detach(self, token: ScopeToken) -> None:
        token.binding.restore()
        if token.provider is not None:
            token.provider.activate(token.previous)

    def get_current(self) -> Context:
        attached = self._attached.get()
        bridge = self.bridge
        if bridge is None:
            return attached.context
        provider = bridge.provider()
        if provider is None:
            return attached.context
        active = provider.active()
        if active is attached.native:
            return attached.context
        return bridge.from_native(cast(ActiveTrace, active), attached.context)

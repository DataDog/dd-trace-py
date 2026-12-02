from collections.abc import Callable
from typing import Any
from typing import Literal
from typing import Optional
from typing import cast

from opentelemetry.baggage import clear
from opentelemetry.baggage import get_all
from opentelemetry.baggage import set_baggage
from opentelemetry.context.context import Context
from opentelemetry.trace import INVALID_SPAN
from opentelemetry.trace import NonRecordingSpan
from opentelemetry.trace import Span as OtelSpan
from opentelemetry.trace import SpanContext
from opentelemetry.trace import get_current_span
from opentelemetry.trace import set_span_in_context
from opentelemetry.trace.span import DEFAULT_TRACE_OPTIONS
from opentelemetry.trace.span import TraceFlags
from opentelemetry.trace.span import TraceState

from ddtrace.internal import core
from ddtrace.internal.constants import W3C_TRACEPARENT_KEY
from ddtrace.internal.native._native import Context as NativeContext
from ddtrace.internal.native._native import DefaultContextProvider
from ddtrace.internal.native._native import SpanData
from ddtrace.internal.opentelemetry._context import ActiveTrace
from ddtrace.internal.opentelemetry._context import ScopedContextProvider
from ddtrace.internal.opentelemetry._context import ScopedRuntimeContext
from ddtrace.internal.opentelemetry.span import Span
from ddtrace.internal.settings._config import config
from ddtrace.propagation.http import _TraceContext


def _otel_to_dd_span_context(otel_span: OtelSpan) -> NativeContext:
    sc = otel_span.get_span_context()
    flags: Optional[Literal[0, 1]] = None
    meta = None
    if config._otel_trace_semantics_enabled:
        flags = 1 if sc.trace_flags & TraceFlags.SAMPLED else 0
        meta = {W3C_TRACEPARENT_KEY: f"00-{sc.trace_id:032x}-{sc.span_id:016x}-{int(sc.trace_flags):02x}"}
    else:
        flags = None if sc.trace_flags is DEFAULT_TRACE_OPTIONS else sc.trace_flags
    context = _TraceContext._get_context(sc.trace_id, sc.span_id, flags, sc.trace_state.to_header(), meta=meta)
    if config._otel_trace_semantics_enabled:
        context._is_remote = sc.is_remote
    return context


class NativeContextBridge:
    def provider(self, scope: Optional[Callable[[], ActiveTrace]] = None) -> Any:
        tracer = core.root.get_item("tracer")
        if tracer is None:
            return None
        provider = tracer.context_provider
        if scope is not None and type(provider) is DefaultContextProvider:
            provider = ScopedContextProvider(scope)
            tracer.context_provider = provider
        return provider

    def to_native(self, context: Context) -> ActiveTrace:
        span = get_current_span(context)
        baggage = dict(get_all(context))
        if isinstance(span, Span):
            return cast(SpanData, span._ddspan)
        if span is INVALID_SPAN or not span.get_span_context().is_valid:
            return NativeContext(baggage=baggage) if baggage else None
        native = _otel_to_dd_span_context(span)
        native._baggage = baggage
        return native

    def from_native(self, active: ActiveTrace, base: Context) -> Context:
        base = clear(base)
        if isinstance(active, SpanData):
            context = set_span_in_context(Span(cast(Any, active)), base)
            native = active.context
        elif isinstance(active, NativeContext):
            sc = SpanContext(
                active.trace_id or 0,
                active.span_id or 0,
                active._is_remote,
                TraceFlags(active._trace_flags),
                TraceState(active._tracestate_entries()),
            )
            context = set_span_in_context(NonRecordingSpan(sc), base)
            native = active
        else:
            return set_span_in_context(INVALID_SPAN, base)
        for key, value in native._baggage.items():
            context = set_baggage(key, value, context)
        return context


def _inherit_scoped_baggage(span: Any) -> None:
    context = core.root.get_item("otel_runtime_context")
    if context is None or not isinstance(context, ScopedRuntimeContext):
        return
    current = context.attached_context()
    parent = get_current_span(current).get_span_context()
    if span.parent_id != parent.span_id or span.trace_id != parent.trace_id:
        return
    native = span.context.copy(span.trace_id, span.span_id)
    native._baggage = dict(get_all(current))
    span.context = native


def copy_context_baggage(span: Any, context: Context) -> None:
    native = span.context.copy(span.trace_id, span.span_id)
    native._baggage = dict(get_all(context))
    span.context = native


if config._otel_trace_semantics_enabled:
    ScopedRuntimeContext.bridge = NativeContextBridge()
    core.on("trace.span_start", _inherit_scoped_baggage)

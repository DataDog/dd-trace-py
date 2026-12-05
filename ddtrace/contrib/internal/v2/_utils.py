from typing import Any

from opentelemetry.trace import Span as OtelSpan

from ddtrace.internal.native._native import SpanData


def native_span(span: OtelSpan, integration: str, span_type: str) -> Any:
    native = getattr(span, "_ddspan", None)
    if not isinstance(native, SpanData):
        raise RuntimeError("v2 integrations require the Datadog OpenTelemetry tracer provider")
    native.span_type = span_type
    native._set_attribute("component", integration)
    return native


def check_patch(module: Any, instrumentor: Any) -> None:
    if getattr(module, "_datadog_patch", False) or getattr(module, "__datadog_patch", False):
        raise RuntimeError("Choose either the existing Datadog integration or v2 for this library")
    if instrumentor.is_instrumented_by_opentelemetry:
        raise RuntimeError("OpenTelemetry instrumentation is already enabled for this library")

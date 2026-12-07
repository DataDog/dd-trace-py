from __future__ import annotations

from typing import Any

from ddtrace.internal.opentelemetry.exporters.exporter_telemetry import record_metrics_export_attempt
from ddtrace.internal.opentelemetry.exporters.exporter_telemetry import record_metrics_export_result
from ddtrace.vendor.otel_exporters.grpc.metric_exporter import OTLPMetricExporter as _OTLPMetricExporter


class OTLPMetricExporter(_OTLPMetricExporter):
    def export(self, metrics_data: Any, timeout_millis: float = 10_000, **kwargs: Any) -> Any:
        record_metrics_export_attempt("grpc")
        result = super().export(metrics_data, timeout_millis=timeout_millis, **kwargs)
        record_metrics_export_result(result, "grpc")
        return result

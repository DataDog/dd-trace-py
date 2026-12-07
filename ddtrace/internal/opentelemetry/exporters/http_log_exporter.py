from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ddtrace.internal.opentelemetry.exporters.exporter_telemetry import record_log_records
from ddtrace.vendor.otel_exporters.http._log_exporter import OTLPLogExporter as _OTLPLogExporter


class OTLPLogExporter(_OTLPLogExporter):
    def export(self, batch: Sequence[Any], *args: Any, **kwargs: Any) -> Any:
        record_log_records(len(batch), "http")
        return super().export(batch, *args, **kwargs)

from importlib import import_module
from importlib.metadata import version
from types import SimpleNamespace

import pytest


pytest.importorskip("opentelemetry.sdk")
pytest.importorskip("opentelemetry.exporter.otlp.proto.common")
if tuple(int(part) for part in version("opentelemetry-exporter-otlp-proto-common").split(".")[:2]) < (1, 18):
    pytest.skip("The built-in exporters require OpenTelemetry 1.18 or later", allow_module_level=True)


@pytest.fixture(autouse=True)
def exporter_environment(monkeypatch):
    import os

    for name in os.environ:
        if name.startswith("OTEL_EXPORTER_OTLP_") or name.lower() in ("http_proxy", "https_proxy", "all_proxy"):
            monkeypatch.delenv(name)


@pytest.fixture(params=["http", "grpclib"])
def transport(request):
    if request.param == "grpclib":
        pytest.importorskip("grpclib")
    return request.param


def test_metrics_export_encodes_payload(monkeypatch, transport):
    from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.metrics.export import MetricExportResult

    module = import_module(f"ddtrace.internal.opentelemetry.exporters.{transport}_metric_exporter")
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    provider.get_meter("test").create_counter("requests").add(2, {"route": "/items"})
    exporter = module.OTLPMetricExporter(endpoint="http://127.0.0.1:4317")
    captured = []
    monkeypatch.setattr(
        exporter, "_export", lambda payload, *args: captured.append(payload) or MetricExportResult.SUCCESS
    )
    try:
        assert exporter.export(reader.get_metrics_data()) is MetricExportResult.SUCCESS
    finally:
        exporter.shutdown()
        provider.shutdown()
    payload = captured[0]
    request = ExportMetricsServiceRequest.FromString(payload) if isinstance(payload, bytes) else payload
    metric = request.resource_metrics[0].scope_metrics[0].metrics[0]
    assert metric.name == "requests"
    assert metric.sum.data_points[0].as_int == 2
    assert metric.sum.data_points[0].attributes[0].value.string_value == "/items"


def test_logs_export_encodes_payload(monkeypatch, transport):
    from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest

    module = import_module(f"ddtrace.internal.opentelemetry.exporters.{transport}_log_exporter")
    batch = [object()]
    request = ExportLogsServiceRequest()
    request.resource_logs.add().scope_logs.add().log_records.add().body.string_value = "hello"
    encoded = []
    monkeypatch.setattr(module, "encode_logs", lambda records: encoded.append(records) or request)
    exporter = module.OTLPLogExporter(endpoint="http://127.0.0.1:4317")
    captured = []
    monkeypatch.setattr(exporter, "_export", lambda payload, success, *args: captured.append(payload) or success)
    try:
        assert exporter.export(batch) is module.LogExportResult.SUCCESS
    finally:
        exporter.shutdown()
    assert encoded == [batch]
    payload = captured[0]
    assert (ExportLogsServiceRequest.FromString(payload) if isinstance(payload, bytes) else payload) == request


@pytest.mark.parametrize("signal", ["metrics", "logs"])
def test_http_configuration_and_shutdown(monkeypatch, signal):
    from ddtrace.internal.opentelemetry.exporters.http_exporter import HttpExporter

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector.example:4318/base/")
    monkeypatch.setenv(f"OTEL_EXPORTER_OTLP_{signal.upper()}_HEADERS", "api-key=test")
    exporter = HttpExporter(signal, f"/v1/{signal}")
    monkeypatch.setattr(exporter, "_send", lambda payload, timeout: (200, None))
    try:
        assert exporter._endpoint == f"http://collector.example:4318/base/v1/{signal}"
        assert ("api-key", "test") in exporter._headers
        assert exporter._export(b"payload", True, False, 1000) is True
        assert exporter.force_flush() is True
        exporter.shutdown()
        assert exporter._export(b"payload", True, False, 1000) is False
    finally:
        exporter.shutdown()


def test_http_export_failure(monkeypatch):
    from ddtrace.internal.opentelemetry.exporters.http_exporter import HttpExporter

    exporter = HttpExporter("metrics", "/v1/metrics")
    monkeypatch.setattr(exporter, "_send", lambda payload, timeout: (400, None))
    try:
        assert exporter._export(b"payload", True, False, 1000) is False
    finally:
        exporter.shutdown()


def test_encoding_failure(monkeypatch, transport):
    from opentelemetry.sdk.metrics.export import MetricExportResult

    module = import_module(f"ddtrace.internal.opentelemetry.exporters.{transport}_metric_exporter")
    monkeypatch.setattr(module, "encode_metrics", lambda data: SimpleNamespace())
    exporter = module.OTLPMetricExporter(endpoint="http://127.0.0.1:4317")
    try:
        assert exporter.export(None) is MetricExportResult.FAILURE
    finally:
        exporter.shutdown()

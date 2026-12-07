from importlib import import_module
from importlib.metadata import version
import os

import pytest


pytest.importorskip("opentelemetry.sdk")
if tuple(int(part) for part in version("opentelemetry-sdk").split(".")[:2]) < (1, 41):
    pytest.skip("The vendored exporters require SDK 1.41.1 or later", allow_module_level=True)


@pytest.mark.parametrize("signal", ["metric", "log"])
def test_http_configuration_and_shutdown(monkeypatch, signal):
    for name in os.environ:
        if name.startswith("OTEL_EXPORTER_OTLP_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector.example:4318/base/")
    monkeypatch.setenv(f"OTEL_EXPORTER_OTLP_{signal.upper()}S_HEADERS", "api-key=test")
    module = import_module(f"ddtrace.internal.opentelemetry.exporters.http_{signal}_exporter")
    exporter = getattr(module, f"OTLP{signal.title()}Exporter")()
    try:
        assert exporter._endpoint == f"http://collector.example:4318/base/v1/{signal}s"
        assert exporter._session.headers["api-key"] == "test"
        assert exporter.force_flush() is True
    finally:
        exporter.shutdown()
    assert exporter._session._closed

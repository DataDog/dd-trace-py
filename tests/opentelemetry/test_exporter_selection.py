from collections import Counter
from importlib import import_module
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version
from itertools import product
import os
from types import SimpleNamespace

import pytest


pytest.importorskip("opentelemetry.sdk")
pytest.importorskip("grpclib")
if tuple(map(int, version("opentelemetry-sdk").split(".")[:3])) < (1, 41, 1):
    pytest.skip("Vendored exporters require SDK 1.41.1", allow_module_level=True)

from ddtrace.internal.constants import OTLP_HTTP_EXPORT_HEADER  # noqa: E402
from ddtrace.internal.constants import OTLP_HTTP_EXPORT_HEADER_VALUE  # noqa: E402
from ddtrace.internal.opentelemetry import exporters  # noqa: E402
from ddtrace.internal.opentelemetry.exporters import exporter_telemetry  # noqa: E402
from ddtrace.vendor.otel_exporters.http import Compression  # noqa: E402
from tests.opentelemetry.test_upstream_exporters import assert_exported  # noqa: E402
from tests.opentelemetry.test_upstream_exporters import export_payload  # noqa: E402
from tests.opentelemetry.test_upstream_exporters import receiver  # noqa: E402


@pytest.fixture(params=list(product(("metrics", "logs"), ("grpc", "http/protobuf"))))
def selection(request, monkeypatch):
    for name in os.environ:
        if name.startswith(("OTEL_EXPORTER_OTLP_", "OTEL_PYTHON_EXPORTER_OTLP_")) or name.lower() in (
            "http_proxy",
            "https_proxy",
            "all_proxy",
            "grpc_proxy",
            "no_proxy",
            "no_grpc_proxy",
        ):
            monkeypatch.delenv(name)
    signal, protocol = request.param
    monkeypatch.setattr(exporters.otel_config.exporter, signal.upper() + "_COMPRESSION", "none")
    return signal, protocol, getattr(exporters, f"get_{signal}_exporter")


@pytest.mark.parametrize("reason", ["old_version", "compression", "proxy", "provider", "missing_builtin"])
def test_optional_upstream_fallback(monkeypatch, selection, reason):
    signal, protocol, select = selection
    if protocol != "grpc" and reason in ("compression", "proxy"):
        pytest.skip("HTTP compression and proxies work with the vendored exporter")
    result = SimpleNamespace(value=0)

    class InstalledExporter:
        def __init__(self, **kwargs):
            pass

        def export(self, *args, **kwargs):
            return result

    def load(module):
        if module.startswith("ddtrace."):
            if reason == "missing_builtin":
                raise ImportError("Unavailable transport")
            return import_module(module)
        name = "OTLPMetricExporter" if signal == "metrics" else "OTLPLogExporter"
        return SimpleNamespace(Compression=Compression, **{name: InstalledExporter})

    monkeypatch.setattr(exporters, "import_module", load)
    monkeypatch.setattr(exporter_telemetry, "set_http_exporter_marker", lambda exporter: None)
    if reason == "old_version":

        def installed_version(distribution):
            if distribution == "opentelemetry-exporter-otlp-proto-common":
                raise PackageNotFoundError(distribution)
            return "1.34.0"

        monkeypatch.setattr(exporters, "version", installed_version)
    elif reason == "compression":
        monkeypatch.setattr(exporters.otel_config.exporter, signal.upper() + "_COMPRESSION", "gzip")
    elif reason == "proxy":
        monkeypatch.setenv("https_proxy", "http://proxy.example:8080")
    elif reason == "provider":
        read_setting = exporters.env.get

        def registered_setting(name, *args, **kwargs):
            assert not name.endswith("_CREDENTIAL_PROVIDER")
            return read_setting(name, *args, **kwargs)

        monkeypatch.setattr(exporters.env, "get", registered_setting)
        transport = "grpc" if protocol == "grpc" else "http"
        monkeypatch.setenv(
            f"OTEL_PYTHON_EXPORTER_OTLP_{transport.upper()}_{signal.upper()}_CREDENTIAL_PROVIDER", "custom"
        )
    assert select(protocol)().export([]) is result


def test_missing_exporters_return_none(monkeypatch, selection):
    _, protocol, select = selection
    warnings = []

    def unavailable(_):
        raise ImportError("Exporter not installed")

    monkeypatch.setattr(exporters, "import_module", unavailable)
    monkeypatch.setattr(exporters.log, "warning", lambda message, *args: warnings.append(message % args))
    assert select(protocol) is None
    transport = "grpc" if protocol == "grpc" else "http"
    assert f"opentelemetry-exporter-otlp-proto-{transport}" in warnings[-1]


@pytest.mark.parametrize("reject", [False, True])
def test_selected_exporter_sends_data_and_telemetry(monkeypatch, selection, reject):
    signal, protocol, select = selection
    transport = "grpc" if protocol == "grpc" else "http"
    counts = Counter()

    def record(namespace, name, count, tags):
        if name.startswith(("otel.log_records", "otel.metrics_export_")):
            assert dict(tags).items() >= {"protocol": transport, "encoding": "protobuf"}.items()
            counts[name] += count

    monkeypatch.setattr(exporter_telemetry.telemetry_writer, "add_count_metric", record)
    with receiver(transport, signal, reject=reject) as (endpoint, received), export_payload(signal) as payload:
        exporter = select(protocol)(endpoint=endpoint, timeout=2)
        try:
            assert exporter.export(payload).name == ("FAILURE" if reject else "SUCCESS")
        finally:
            exporter.shutdown()
    assert len(received) == 1
    assert_exported(received[0], signal)
    if transport == "http":
        assert received[0]["headers"][OTLP_HTTP_EXPORT_HEADER.lower()] == OTLP_HTTP_EXPORT_HEADER_VALUE
    assert counts == (
        {"otel.log_records": 1}
        if signal == "logs"
        else {
            "otel.metrics_export_attempts": 1,
            "otel.metrics_export_failures" if reject else "otel.metrics_export_successes": 1,
        }
    )


def test_grpc_proxy_exclusion_uses_vendored_exporter(monkeypatch, selection):
    signal, protocol, select = selection
    if protocol != "grpc":
        pytest.skip("gRPC-specific proxy setting")
    monkeypatch.setenv("grpc_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("no_grpc_proxy", "127.0.0.1")
    with receiver("grpc", signal) as (endpoint, received), export_payload(signal) as payload:
        monkeypatch.setenv(f"OTEL_EXPORTER_OTLP_{signal.upper()}_ENDPOINT", endpoint)
        exporter = select(protocol)(endpoint=endpoint)
        try:
            assert exporter.export(payload).name == "SUCCESS"
        finally:
            exporter.shutdown()
    assert len(received) == 1
    assert_exported(received[0], signal)

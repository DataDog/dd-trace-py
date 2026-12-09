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

from ddtrace.internal.opentelemetry import exporters  # noqa: E402
from ddtrace.internal.opentelemetry.exporters import exporter_telemetry  # noqa: E402
from ddtrace.vendor.otel_exporters.http import Compression  # noqa: E402


@pytest.fixture(params=list(product(("metrics", "logs"), ("grpc", "http/protobuf"))))
def selection(request, monkeypatch):
    for name in os.environ:
        if name.startswith(("OTEL_EXPORTER_OTLP_", "OTEL_PYTHON_EXPORTER_OTLP_")):
            monkeypatch.delenv(name)
    signal, protocol = request.param
    monkeypatch.setattr(exporters.otel_config.exporter, signal.upper() + "_COMPRESSION", "none")
    monkeypatch.setattr(exporters, "getproxies", lambda: {})
    return signal, protocol, getattr(exporters, f"get_{signal}_exporter")


def test_selects_vendored_exporter(selection):
    signal, protocol, select = selection
    transport = "grpc" if protocol == "grpc" else "http"
    module_name = "metric_exporter" if signal == "metrics" else "_log_exporter"
    module = import_module(f"ddtrace.vendor.otel_exporters.{transport}.{module_name}")
    base = module.OTLPMetricExporter if signal == "metrics" else module.OTLPLogExporter
    cls = select(protocol)
    assert base in cls.__bases__
    assert select(protocol) is cls


@pytest.mark.parametrize("reason", ["old_version", "compression", "proxy", "provider", "missing_builtin"])
def test_optional_upstream_fallback(monkeypatch, selection, reason):
    signal, protocol, select = selection
    if protocol != "grpc" and reason in ("compression", "proxy"):
        pytest.skip("HTTP compression and proxies work with the vendored exporter")
    transport = "grpc" if protocol == "grpc" else "http"
    name = "OTLPMetricExporter" if signal == "metrics" else "OTLPLogExporter"
    upstream = type(name, (), {})
    imported = []

    def load(module):
        if module.startswith("ddtrace."):
            if reason == "missing_builtin":
                raise ImportError("Unavailable transport")
            return import_module(module)
        imported.append(module)
        return SimpleNamespace(Compression=Compression, **{name: upstream})

    monkeypatch.setattr(exporters, "import_module", load)
    if reason == "old_version":
        monkeypatch.setattr(exporters, "_exporter_version", lambda _: "1.34.0")
    elif reason == "compression":
        monkeypatch.setattr(exporters.otel_config.exporter, signal.upper() + "_COMPRESSION", "gzip")
    elif reason == "proxy":
        monkeypatch.setattr(exporters, "getproxies", lambda: {"https": "http://proxy.example:8080"})
        monkeypatch.setattr(exporters, "proxy_bypass", lambda _: False)
    elif reason == "provider":
        read_setting = exporters.env.get

        def registered_setting(name, *args, **kwargs):
            assert not name.endswith("_CREDENTIAL_PROVIDER")
            return read_setting(name, *args, **kwargs)

        monkeypatch.setattr(exporters.env, "get", registered_setting)
        monkeypatch.setenv(
            f"OTEL_PYTHON_EXPORTER_OTLP_{transport.upper()}_{signal.upper()}_CREDENTIAL_PROVIDER", "custom"
        )
    assert issubclass(select(protocol), upstream)
    module = "metric_exporter" if signal == "metrics" else "_log_exporter"
    assert imported == [f"opentelemetry.exporter.otlp.proto.{transport}.{module}"]


def test_missing_exporters_return_none(monkeypatch, selection):
    _, protocol, select = selection

    def unavailable(_):
        raise ImportError("Exporter not installed")

    monkeypatch.setattr(exporters, "import_module", unavailable)
    assert select(protocol) is None


def test_version_falls_back_to_upstream_package(monkeypatch, selection):
    _, protocol, _ = selection
    transport = "grpc" if protocol == "grpc" else "http"

    def installed_version(distribution):
        if distribution == "opentelemetry-exporter-otlp-proto-common":
            raise PackageNotFoundError(distribution)
        assert distribution == f"opentelemetry-exporter-otlp-proto-{transport}"
        return "1.17.0"

    monkeypatch.setattr(exporters, "version", installed_version)
    assert exporters._exporter_version(protocol) == "1.17.0"


@pytest.mark.parametrize("upstream", [False, True])
def test_exporter_telemetry(monkeypatch, selection, upstream):
    signal, protocol, select = selection
    result = SimpleNamespace(value=0)
    counts = []
    monkeypatch.setattr(
        exporter_telemetry.telemetry_writer,
        "add_count_metric",
        lambda namespace, name, count, tags: counts.append((name, count, tags)),
    )
    if upstream:

        class Exporter:
            def __init__(self, **kwargs):
                self._headers = {}
                self._session = SimpleNamespace(headers={})

            def export(self, *args, **kwargs):
                return result

        name = "OTLPMetricExporter" if signal == "metrics" else "OTLPLogExporter"
        monkeypatch.setattr(exporters, "_exporter_version", lambda _: "1.34.0")
        monkeypatch.setattr(
            exporters, "import_module", lambda _: SimpleNamespace(Compression=Compression, **{name: Exporter})
        )
    cls = select(protocol)
    if not upstream:
        base = cls.__bases__[-1]
        monkeypatch.setattr(base, "export", lambda *args, **kwargs: result)
    exporter = cls(endpoint="http://localhost:4317")
    try:
        assert exporter.export([object(), object()]) is result
    finally:
        if not upstream:
            exporter.shutdown()
    tags = (("protocol", "grpc" if protocol == "grpc" else "http"), ("encoding", "protobuf"))
    assert counts == (
        [("otel.log_records", 2, tags)]
        if signal == "logs"
        else [("otel.metrics_export_attempts", 1, tags), ("otel.metrics_export_successes", 1, tags)]
    )

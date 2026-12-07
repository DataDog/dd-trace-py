from __future__ import annotations

from functools import cache
from importlib import import_module
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version
from typing import Any
from urllib.parse import urlparse
from urllib.request import getproxies
from urllib.request import proxy_bypass

from ddtrace.internal.logger import get_logger
from ddtrace.internal.opentelemetry.exporters.exporter_telemetry import logs_exporter_with_telemetry
from ddtrace.internal.opentelemetry.exporters.exporter_telemetry import metrics_exporter_with_telemetry
from ddtrace.internal.settings import env
from ddtrace.internal.settings._opentelemetry import otel_config


log = get_logger(__name__)

_MINIMUM_SUPPORTED_VERSION = (1, 15, 0)
_MINIMUM_LIGHTWEIGHT_VERSION = (1, 41, 1)


def get_metrics_exporter(protocol: str, compression: Any = None) -> type[Any] | None:
    return _get_exporter("metrics", protocol, compression)


def get_logs_exporter(protocol: str, compression: Any = None) -> type[Any] | None:
    return _get_exporter("logs", protocol, compression)


def _get_exporter(signal: str, protocol: str, compression: Any) -> type[Any] | None:
    name = signal.title()
    if protocol not in ("grpc", "http/protobuf"):
        log.warning(
            "OpenTelemetry %s exporter protocol '%s' is not supported. Use 'grpc' or 'http/protobuf'.",
            name,
            protocol,
        )
        return None
    transport = "grpc" if protocol == "grpc" else "http"
    exporter_name = "OTLPMetricExporter" if signal == "metrics" else "OTLPLogExporter"
    module_name = "metric_exporter" if signal == "metrics" else "_log_exporter"
    try:
        exporter_version = _exporter_version(protocol)
        if not _is_supported(exporter_version):
            log.warning(
                "OpenTelemetry %s exporter for %s requires version %r or higher, but found version %r.",
                name,
                protocol,
                _MINIMUM_SUPPORTED_VERSION,
                exporter_version,
            )
            return None
        use_builtin = _supports_lightweight_exporter(exporter_version) and not _custom_transport_configured(
            transport, signal
        )
        if transport == "grpc":
            use_builtin = use_builtin and not (
                _grpc_compression_configured(signal, compression) or _grpc_proxy_configured(signal)
            )
        if use_builtin:
            implementation = "grpclib" if transport == "grpc" else "http"
            try:
                module = import_module(
                    f"ddtrace.internal.opentelemetry.exporters.{implementation}_{signal[:-1]}_exporter"
                )
                return _exporter_with_compression(getattr(module, exporter_name), signal)
            except ImportError:
                pass
        module = import_module(f"opentelemetry.exporter.otlp.proto.{transport}.{module_name}")
        wrap = metrics_exporter_with_telemetry if signal == "metrics" else logs_exporter_with_telemetry
        return wrap(getattr(module, exporter_name), transport)
    except ImportError as error:
        log.warning(
            "OpenTelemetry %s exporter for %s is not available. "
            "Install ddtrace[opentelemetry] before enabling OpenTelemetry %s support: %s",
            name,
            protocol,
            name,
            str(error),
        )
        return None


def _exporter_version(protocol: str) -> str:
    try:
        return version("opentelemetry-exporter-otlp-proto-common")
    except PackageNotFoundError:
        distribution = {
            "grpc": "opentelemetry-exporter-otlp-proto-grpc",
            "http/protobuf": "opentelemetry-exporter-otlp-proto-http",
        }.get(protocol)
        if distribution is None:
            raise ImportError(f"Unsupported OpenTelemetry exporter protocol: {protocol}")
        return version(distribution)


def _is_supported(exporter_version: str) -> bool:
    return _parse_version(exporter_version) >= _MINIMUM_SUPPORTED_VERSION


def _supports_lightweight_exporter(exporter_version: str) -> bool:
    return _parse_version(exporter_version) >= _MINIMUM_LIGHTWEIGHT_VERSION


@cache
def _exporter_with_compression(exporter_class: type[Any], signal: str) -> type[Any]:
    class ConfiguredExporter(exporter_class):  # type: ignore[misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            if kwargs.get("compression") is None:
                kwargs["compression"] = getattr(otel_config.exporter, signal.upper() + "_COMPRESSION")
            compression = kwargs.get("compression")
            if isinstance(compression, str):
                if exporter_class.__module__.rsplit(".", 1)[-1].startswith("http_"):
                    from ddtrace.vendor.otel_exporters.http import Compression

                    kwargs["compression"] = Compression(compression.lower())
                elif compression.lower() in ("", "none", "nocompression"):
                    from ddtrace.internal.opentelemetry.exporters._adapters.grpc import Compression as GRPCCompression

                    kwargs["compression"] = GRPCCompression.NoCompression
            super().__init__(*args, **kwargs)

    ConfiguredExporter.__module__ = exporter_class.__module__
    ConfiguredExporter.__name__ = exporter_class.__name__
    ConfiguredExporter.__qualname__ = exporter_class.__qualname__
    return ConfiguredExporter


def _custom_transport_configured(protocol: str, signal: str) -> bool:
    prefix = f"OTEL_PYTHON_EXPORTER_OTLP_{protocol.upper()}"
    return bool(env.get(f"{prefix}_{signal.upper()}_CREDENTIAL_PROVIDER") or env.get(f"{prefix}_CREDENTIAL_PROVIDER"))


def _grpc_compression_configured(signal: str, compression: Any = None) -> bool:
    configured = (
        compression if compression is not None else getattr(otel_config.exporter, signal.upper() + "_COMPRESSION")
    )
    name = str(getattr(configured, "name", configured)).strip().lower()
    return name not in ("", "none", "nocompression")


def _grpc_proxy_configured(signal: str) -> bool:
    prefix = f"OTEL_EXPORTER_OTLP_{signal.upper()}"
    endpoint = env.get(f"{prefix}_ENDPOINT") or env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or "http://localhost:4317"
    parsed = urlparse(endpoint if "://" in endpoint else f"//{endpoint}")
    if not parsed.hostname:
        return False
    bypass_host = parsed.netloc.rsplit("@", 1)[-1]
    if proxy_bypass(bypass_host):
        return False
    proxies = getproxies()
    return any(proxies.get(name) for name in ("grpc", "https", "http", "all"))


def _parse_version(exporter_version: str) -> tuple[int, int, int]:
    major, minor, patch = exporter_version.split(".")[:3]
    return int(major), int(minor), int(patch)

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
_MINIMUM_LIGHTWEIGHT_VERSION = (1, 18, 0)


def get_metrics_exporter(protocol: str, compression: Any = None) -> type[Any] | None:
    """Return the metrics exporter class for protocol, if one is available."""
    if protocol not in ("grpc", "http/protobuf"):
        log.warning(
            "OpenTelemetry Metrics exporter protocol '%s' is not supported. Use 'grpc' or 'http/protobuf'.",
            protocol,
        )
        return None
    try:
        exporter_version = _exporter_version(protocol)
        if not _is_supported(exporter_version):
            log.warning(
                "OpenTelemetry Metrics exporter for %s requires version %r or higher, but found version %r.",
                protocol,
                _MINIMUM_SUPPORTED_VERSION,
                exporter_version,
            )
            return None

        if protocol == "grpc":
            if (
                _supports_lightweight_exporter(exporter_version)
                and not _grpc_compression_configured("metrics", compression)
                and not _grpc_proxy_configured("metrics")
            ):
                try:
                    from ddtrace.internal.opentelemetry.exporters.grpclib_metric_exporter import (
                        OTLPMetricExporter as GRPCMetricExporter,
                    )

                    return _exporter_with_compression(GRPCMetricExporter, "metrics")
                except ImportError:
                    pass
            module = import_module("opentelemetry.exporter.otlp.proto.grpc.metric_exporter")
            return metrics_exporter_with_telemetry(module.OTLPMetricExporter, "grpc")

        if protocol == "http/protobuf":
            if _supports_lightweight_exporter(exporter_version):
                from ddtrace.internal.opentelemetry.exporters.http_metric_exporter import (
                    OTLPMetricExporter as HTTPMetricExporter,
                )

                return _exporter_with_compression(HTTPMetricExporter, "metrics")
            module = import_module("opentelemetry.exporter.otlp.proto.http.metric_exporter")
            return metrics_exporter_with_telemetry(module.OTLPMetricExporter, "http")

    except ImportError as e:
        log.warning(
            "OpenTelemetry Metrics exporter for %s is not available. "
            "Install ddtrace[opentelemetry] before enabling OpenTelemetry Metrics support: %s",
            protocol,
            str(e),
        )
    return None


def get_logs_exporter(protocol: str, compression: Any = None) -> type[Any] | None:
    """Return the logs exporter class for protocol, if one is available."""
    if protocol not in ("grpc", "http/protobuf"):
        log.warning(
            "OpenTelemetry Logs exporter protocol '%s' is not supported. Use 'grpc' or 'http/protobuf'.",
            protocol,
        )
        return None
    try:
        exporter_version = _exporter_version(protocol)
        if not _is_supported(exporter_version):
            log.warning(
                "OpenTelemetry Logs exporter for %s requires version %r or higher, but found version %r. "
                "Please upgrade the appropriate opentelemetry-exporter package.",
                protocol,
                _MINIMUM_SUPPORTED_VERSION,
                exporter_version,
            )
            return None

        if protocol == "grpc":
            if (
                _supports_lightweight_exporter(exporter_version)
                and not _grpc_compression_configured("logs", compression)
                and not _grpc_proxy_configured("logs")
            ):
                try:
                    from ddtrace.internal.opentelemetry.exporters.grpclib_log_exporter import (
                        OTLPLogExporter as GRPCLogExporter,
                    )

                    return _exporter_with_compression(GRPCLogExporter, "logs")
                except ImportError:
                    pass
            module = import_module("opentelemetry.exporter.otlp.proto.grpc._log_exporter")
            return logs_exporter_with_telemetry(module.OTLPLogExporter, "grpc")

        if protocol == "http/protobuf":
            if _supports_lightweight_exporter(exporter_version):
                from ddtrace.internal.opentelemetry.exporters.http_log_exporter import (
                    OTLPLogExporter as HTTPLogExporter,
                )

                return _exporter_with_compression(HTTPLogExporter, "logs")
            module = import_module("opentelemetry.exporter.otlp.proto.http._log_exporter")
            return logs_exporter_with_telemetry(module.OTLPLogExporter, "http")

    except ImportError as e:
        log.warning(
            "OpenTelemetry Logs exporter for %s is not available. "
            "Install ddtrace[opentelemetry] before enabling OpenTelemetry Logs support: %s",
            protocol,
            str(e),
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
            super().__init__(*args, **kwargs)

    ConfiguredExporter.__module__ = exporter_class.__module__
    ConfiguredExporter.__name__ = exporter_class.__name__
    ConfiguredExporter.__qualname__ = exporter_class.__qualname__
    return ConfiguredExporter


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
    return bool(proxies.get("grpc") or proxies.get(parsed.scheme or "https") or proxies.get("all"))


def _parse_version(exporter_version: str) -> tuple[int, int, int]:
    major, minor, patch = exporter_version.split(".")[:3]
    return int(major), int(minor), int(patch)

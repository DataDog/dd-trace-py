from typing import Any

from ddtrace.internal.constants import OTLP_HTTP_EXPORT_HEADER
from ddtrace.internal.constants import OTLP_HTTP_EXPORT_HEADER_VALUE
from ddtrace.internal.settings import env
from ddtrace.internal.settings._core import CONFIGURED_SOURCES
from ddtrace.internal.settings._core import FLEET_CONFIG
from ddtrace.internal.settings._core import LOCAL_CONFIG


def get_sdk_compression(compression: str, protocol: str) -> Any:
    """Convert a validated compression name to the optional exporter's enum."""
    if protocol == "grpc":
        from grpc import Compression as GRPCCompression

        return {"none": GRPCCompression.NoCompression, "gzip": GRPCCompression.Gzip}[compression]

    from opentelemetry.exporter.otlp.proto.http import Compression as HTTPCompression

    return {
        "none": HTTPCompression.NoCompression,
        "gzip": HTTPCompression.Gzip,
        "deflate": HTTPCompression.Deflate,
    }[compression]


def set_http_exporter_marker(exporter: Any) -> None:
    client = getattr(exporter, "_client", None)
    if client is not None:
        client._headers[OTLP_HTTP_EXPORT_HEADER] = OTLP_HTTP_EXPORT_HEADER_VALUE
        return

    exporter._headers[OTLP_HTTP_EXPORT_HEADER] = OTLP_HTTP_EXPORT_HEADER_VALUE
    exporter._session.headers[OTLP_HTTP_EXPORT_HEADER] = OTLP_HTTP_EXPORT_HEADER_VALUE


_OTLP_EXPORTER_PREFIX = "OTEL_EXPORTER_OTLP_"
_OTLP_SIGNALS = ("TRACES", "METRICS", "LOGS")


def export_otlp_exporter_settings(signal: str) -> None:
    """Set the OTLP exporter settings of a signal (LOGS or METRICS), and those of every signal, of the stable
    configuration files in the environment, where the OpenTelemetry SDK exporters read them.

    Each setting gets the value of the source of the highest precedence that sets it. The settings of the other signals
    are left alone, as ddtrace may have set them up already, like the headers of an agentless export.
    """
    for name in {*FLEET_CONFIG, *LOCAL_CONFIG}:
        if not name.startswith(_OTLP_EXPORTER_PREFIX):
            continue
        scope = name[len(_OTLP_EXPORTER_PREFIX) :].split("_", 1)[0]
        if scope in _OTLP_SIGNALS and scope != signal:
            continue
        env[name] = CONFIGURED_SOURCES[name]

import logging
from types import FunctionType
from typing import Any
from typing import Optional
from typing import cast

import opentelemetry.version

from ddtrace import config
from ddtrace.internal.logger import get_logger
from ddtrace.internal.opentelemetry.exporters import get_logs_exporter
from ddtrace.internal.settings import env
from ddtrace.internal.settings._agentless import config as agentless_config
from ddtrace.internal.settings._opentelemetry import otel_config
from ddtrace.internal.settings._opentelemetry import otel_resource_attributes
from ddtrace.internal.wrapping import wrap


log = get_logger(__name__)

MINIMUM_SUPPORTED_VERSION = (1, 15, 0)
API_VERSION = tuple(int(x) for x in opentelemetry.version.__version__.split(".")[:3])

DEFAULT_PROTOCOL = "grpc"
DD_LOGS_PROVIDER_CONFIGURED = False


def set_otel_logs_provider() -> None:
    """Set up the OpenTelemetry Logs exporter if not already configured."""
    if not _should_configure_logs_exporter():
        return

    resource = _build_resource()
    if resource is None:
        return

    protocol = otel_config.exporter.LOGS_PROTOCOL
    exporter_class = get_logs_exporter(protocol)
    if exporter_class is None:
        return

    if not _initialize_logging(exporter_class, protocol, resource):
        return

    global DD_LOGS_PROVIDER_CONFIGURED
    DD_LOGS_PROVIDER_CONFIGURED = True
    # Disable log injection to prevent duplicate log attributes from being sent.
    config._logs_injection = False


def _should_configure_logs_exporter() -> bool:
    """Check if the OpenTelemetry Logs exporter should be configured."""
    if DD_LOGS_PROVIDER_CONFIGURED:
        log.warning("OpenTelemetry Logs exporter was already configured by ddtrace, skipping setup.")
        return False

    if API_VERSION < MINIMUM_SUPPORTED_VERSION:
        log.warning(
            "OpenTelemetry API requires version %s or higher to enable logs collection. Found version %s. "
            "Please upgrade the opentelemetry-api package before enabling ddtrace OpenTelemetry Logs support.",
            ".".join(str(x) for x in MINIMUM_SUPPORTED_VERSION),
            ".".join(str(x) for x in API_VERSION),
        )
        return False

    return True


def _build_resource() -> Optional[Any]:
    """Build an OpenTelemetry Resource using DD_TAGS and OTEL_RESOURCE_ATTRIBUTES."""
    try:
        from opentelemetry.sdk.resources import Resource

        return Resource.create(otel_resource_attributes())
    except ImportError:
        log.warning(
            "OpenTelemetry SDK is not installed, opentelemetry logs will not be enabled. "
            "Install ddtrace[opentelemetry] before enabling OpenTelemetry Logs support."
        )
        return None


class _SelfTelemetryLogFilter(logging.Filter):
    """Exclude ddtrace and OpenTelemetry logs to prevent recursive telemetry export."""

    _EXCLUDED_NAMESPACES = ("ddtrace", "opentelemetry", "grpclib", "h2", "hpack", "hyperframe")

    def filter(self, record: logging.LogRecord) -> bool:
        name = record.name
        return not any(name == namespace or name.startswith(namespace + ".") for namespace in self._EXCLUDED_NAMESPACES)


def _prepare_agentless_export(endpoint_env_var: str, headers_env_var: str, protocol: str, signal: str) -> None:
    """Set up a direct-to-intake OTLP export, or warn when it cannot work."""
    if not agentless_config.enabled:
        return
    if env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or env.get(endpoint_env_var):
        return

    if protocol.lower() not in ("http/json", "http/protobuf"):
        log.warning(
            "Agentless mode exports OpenTelemetry %s to the Datadog OTLP intake over HTTP, but the "
            "%r protocol is configured. Set OTEL_EXPORTER_OTLP_PROTOCOL to http/protobuf, or point "
            "OTEL_EXPORTER_OTLP_ENDPOINT at a collector that speaks %r.",
            signal,
            protocol,
            protocol,
        )

    if not agentless_config.api_key:
        return
    # Signal-specific headers win over the global ones, so carry those over rather than drop them.
    configured = env.get(headers_env_var) or env.get("OTEL_EXPORTER_OTLP_HEADERS") or ""
    if "dd-api-key" in configured.lower():
        return
    api_key_header = f"dd-api-key={agentless_config.api_key}"
    env[headers_env_var] = f"{configured},{api_key_header}" if configured else api_key_header


def _initialize_logging(exporter_class, protocol, resource):
    """Configure the provider, processor and Python logging handler across SDK versions."""
    # Keep optional SDK imports lazy so disabled logs add no startup dependencies.
    try:
        if API_VERSION >= (1, 46, 0):
            from opentelemetry.instrumentation.logging.handler import LoggingHandler
            from opentelemetry.logs import get_logger_provider
            from opentelemetry.logs import set_logger_provider
            from opentelemetry.sdk.logs import LoggerProvider
            from opentelemetry.sdk.logs.export import BatchLogRecordProcessor

            handler_options = {"log_code_attributes": True}
        else:
            from opentelemetry._logs import get_logger_provider
            from opentelemetry._logs import set_logger_provider
            from opentelemetry.sdk._logs import LoggerProvider
            from opentelemetry.sdk._logs import LoggingHandler
            from opentelemetry.sdk._logs.export import BatchLogRecordProcessor

            handler_options = {}
    except ImportError as e:
        log.warning(
            "The installed OpenTelemetry SDK is missing required components: %s. "
            "Logging exporter not initialized. Install ddtrace[opentelemetry] to include logging instrumentation.",
            str(e),
        )
        return False

    provider = LoggerProvider(resource=resource)
    set_logger_provider(provider)
    if get_logger_provider() is not provider:
        provider.shutdown()
        log.warning(
            "OpenTelemetry Logs provider was configured before ddtrace instrumentation was applied, skipping setup."
        )
        return False

    _prepare_agentless_export("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "OTEL_EXPORTER_OTLP_LOGS_HEADERS", protocol, "logs")
    if "OTEL_EXPORTER_OTLP_ENDPOINT" not in env and "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT" not in env:
        env["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"] = otel_config.exporter.LOGS_ENDPOINT  # ty: ignore[missing-attribute]
    provider.add_log_record_processor(BatchLogRecordProcessor(exporter_class()))
    # Older SDKs also routed their legacy events API through this provider.
    if API_VERSION < (1, 46, 0):
        try:
            from opentelemetry._events import set_event_logger_provider
            from opentelemetry.sdk._events import EventLoggerProvider
        except ImportError:
            pass
        else:
            set_event_logger_provider(EventLoggerProvider(logger_provider=provider))
    handler = LoggingHandler(logger_provider=provider, **handler_options)
    handler.addFilter(_SelfTelemetryLogFilter())
    root = logging.getLogger()
    root.addHandler(handler)

    def basic_config(wrapped, args, kwargs):
        # Match basicConfig's lock so concurrent calls cannot leave the handler detached.
        with logging._lock:  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
            installed = handler in root.handlers
            root.removeHandler(handler)
            try:
                return wrapped(*args, **kwargs)
            finally:
                if installed:
                    root.addHandler(handler)

    wrap(cast(FunctionType, logging.basicConfig), basic_config)
    return True

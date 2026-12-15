import logging
from typing import Any
from typing import Optional

from opentelemetry.trace import get_current_span
import opentelemetry.version

from ddtrace import config
from ddtrace.internal.constants import LOG_ATTR_ENV
from ddtrace.internal.constants import LOG_ATTR_SERVICE
from ddtrace.internal.constants import LOG_ATTR_SPAN_ID
from ddtrace.internal.constants import LOG_ATTR_TRACE_ID
from ddtrace.internal.constants import LOG_ATTR_VALUE_EMPTY
from ddtrace.internal.constants import LOG_ATTR_VALUE_ZERO
from ddtrace.internal.constants import LOG_ATTR_VERSION
from ddtrace.internal.logger import get_logger
from ddtrace.internal.opentelemetry.utils import export_otlp_exporter_settings
from ddtrace.internal.opentelemetry.utils import get_sdk_compression
from ddtrace.internal.opentelemetry.utils import set_http_exporter_marker
from ddtrace.internal.settings import env
from ddtrace.internal.settings._agentless import config as agentless_config
from ddtrace.internal.settings._opentelemetry import _targets_agentless_intake
from ddtrace.internal.settings._opentelemetry import otel_config
from ddtrace.internal.settings._opentelemetry import otel_resource_attributes
from ddtrace.internal.settings._otel_remapper import configured_otel_setting
from ddtrace.internal.telemetry import telemetry_writer
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE
from ddtrace.internal.utils.formats import format_trace_id


log = get_logger(__name__)

MINIMUM_SUPPORTED_VERSION = (1, 15, 0)
API_VERSION = tuple(int(x) for x in opentelemetry.version.__version__.split(".")[:3])

DEFAULT_PROTOCOL = "grpc"
DD_LOGS_PROVIDER_CONFIGURED = False
# Trace correlation fields that log injection adds to every logging.LogRecord. The OTLP log record already
# carries the trace context (trace_id, span_id) and the service, env and version (resource attributes).
LOG_CORRELATION_ATTRIBUTES = frozenset(
    (LOG_ATTR_TRACE_ID, LOG_ATTR_SPAN_ID, LOG_ATTR_SERVICE, LOG_ATTR_ENV, LOG_ATTR_VERSION)
)


def set_otel_logs_provider() -> None:
    """Set up the OpenTelemetry Logs exporter if not already configured."""
    if not _should_configure_logs_exporter():
        return

    resource = _build_resource()
    if resource is None:
        return

    protocol = otel_config.exporter.LOGS_PROTOCOL
    exporter_class = _import_exporter(protocol)
    if exporter_class is None:
        return

    if not _initialize_logging(exporter_class, protocol, resource):
        return

    global DD_LOGS_PROVIDER_CONFIGURED
    DD_LOGS_PROVIDER_CONFIGURED = True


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

    try:
        from opentelemetry._logs._internal import _LOGGER_PROVIDER as logger_provider

        if logger_provider is not None:
            log.warning(
                "OpenTelemetry Logs provider was configured before ddtrace instrumentation was applied, skipping setup."
            )
            return False
    except ImportError as e:
        log.warning(
            "OpenTelemetry Logs support is not available: %s.",
            str(e),
        )
        return False

    log.debug("OpenTelemetry Logs exporter is not configured, proceeding with ddtrace setup.")
    return True


def _build_resource() -> Optional[Any]:
    """Build an OpenTelemetry Resource using DD_TAGS and OTEL_RESOURCE_ATTRIBUTES."""
    try:
        from opentelemetry.sdk.resources import Resource

        return Resource.create(otel_resource_attributes())
    except ImportError:
        log.warning(
            "Install opentelemetry-exporter-otlp, which includes both gRPC and HTTP exporters, before enabling "
            "OTLP logs export."
        )
        return None


def _dd_logs_exporter(otel_exporter: type[Any], protocol: str, encoding: str) -> type[Any]:
    """Create a custom OpenTelemetry Logs exporter that adds telemetry metrics and debug logs."""

    class DDLogsExporter(otel_exporter):
        """A custom OpenTelemetry Logs exporter that adds telemetry metrics and debug logs."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            if kwargs.get("compression") is None:
                kwargs["compression"] = get_sdk_compression(otel_config.exporter.LOGS_COMPRESSION, protocol)
            super().__init__(*args, **kwargs)
            if protocol == "http":
                set_http_exporter_marker(self)

        def export(self, batch: Any, *args: Any, **kwargs: Any) -> Any:
            """Export logs and queues telemetry metrics."""
            telemetry_writer.add_count_metric(
                TELEMETRY_NAMESPACE.TRACERS,
                "otel.log_records",
                len(batch),
                (
                    ("protocol", protocol),
                    ("encoding", encoding),
                ),
            )
            log.debug(
                "Exporting %d OpenTelemetry Logs with %s protocol and %s encoding", len(batch), protocol, encoding
            )
            return super().export(batch, *args, **kwargs)

    return DDLogsExporter


def _import_exporter(protocol):
    """Import the appropriate OpenTelemetry Logs exporter based on the set protocol"""
    try:
        if protocol == "grpc":
            from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter
            from opentelemetry.exporter.otlp.proto.grpc.version import __version__ as exporter_version
        elif protocol == "http/protobuf":
            from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
            from opentelemetry.exporter.otlp.proto.http.version import __version__ as exporter_version
        else:
            log.warning(
                "OpenTelemetry Logs exporter protocol '%s' is not supported. Use 'grpc' or 'http/protobuf'.",
                protocol,
            )
            return None

        if tuple(int(x) for x in exporter_version.split(".")[:3]) < MINIMUM_SUPPORTED_VERSION:
            log.warning(
                "OpenTelemetry Logs exporter for %s requires version %r or higher, but found version %r. "
                "Please upgrade the appropriate opentelemetry-exporter package.",
                protocol,
                MINIMUM_SUPPORTED_VERSION,
                exporter_version,
            )
            return None

        return _dd_logs_exporter(OTLPLogExporter, protocol.split("/")[0], "protobuf")

    except ImportError:
        log.warning(
            "Install opentelemetry-exporter-otlp, which includes both gRPC and HTTP exporters, before enabling "
            "OTLP logs export."
        )
        return None


class _SelfTelemetryLogFilter(logging.Filter):
    """Reject log records emitted by ddtrace's own loggers and by the OpenTelemetry SDK/exporter loggers.

    ``_init_logging`` attaches a ``LoggingHandler`` to the root logger that captures every log record
    that propagates to root. Without this filter, the tracer's own telemetry-pipeline logs (``ddtrace.*``,
    e.g. the per-batch export debug line) and the OpenTelemetry exporter's logs (``opentelemetry.*``,
    e.g. export-failure warnings/errors) would be captured, exported, and -- because exporting emits
    further log records -- captured again, producing a self-amplifying export loop. A tracer must never
    feed its own telemetry-pipeline logs back into its own telemetry export.
    """

    _EXCLUDED_NAMESPACES = ("ddtrace", "opentelemetry")

    def filter(self, record: logging.LogRecord) -> bool:
        name = record.name
        return not any(name == namespace or name.startswith(namespace + ".") for namespace in self._EXCLUDED_NAMESPACES)


def _resource_correlation_values(resource: Any) -> dict[str, str]:
    """The service, env and version the exported OTLP records carry, from the provider's resource."""
    attributes = getattr(resource, "attributes", None) or {}
    env = attributes.get("deployment.environment.name", attributes.get("deployment.environment"))
    return {
        LOG_ATTR_SERVICE: str(attributes.get("service.name") or LOG_ATTR_VALUE_EMPTY),
        LOG_ATTR_ENV: str(env or LOG_ATTR_VALUE_EMPTY),
        LOG_ATTR_VERSION: str(attributes.get("service.version") or LOG_ATTR_VALUE_EMPTY),
    }


def _drop_injected_duplicates(attributes: dict[str, Any], resource_values: dict[str, str]) -> None:
    """Drop each dd.* field whose value the exported OTLP record already carries.

    dd.trace_id and dd.span_id are dropped when they are what log injection sets for the active span ("0" with no
    span); dd.service, dd.env and dd.version when they equal the record's resource values. A field with any other
    value (set by the application through ``extra``, or carried by a forwarded record rebuilt with
    logging.makeLogRecord) is kept. The OTLP handler builds the record synchronously on the thread that logged it,
    so the active span is the one injection read when the record was created.
    """
    if not (config._logs_injection and getattr(logging, "_datadog_patch", False)):
        return
    span_context = get_current_span().get_span_context()
    if span_context.is_valid:
        injected_trace_id = format_trace_id(span_context.trace_id)
        injected_span_id = str(span_context.span_id)
    else:
        injected_trace_id = injected_span_id = LOG_ATTR_VALUE_ZERO
    duplicates = {LOG_ATTR_TRACE_ID: injected_trace_id, LOG_ATTR_SPAN_ID: injected_span_id, **resource_values}
    for key, value in duplicates.items():
        if key not in attributes:
            continue
        # An empty service, env or version is the placeholder injection sets when none is configured. It carries
        # nothing, even when the resource holds an SDK fallback such as "unknown_service".
        if attributes[key] == value or (key in resource_values and attributes[key] == LOG_ATTR_VALUE_EMPTY):
            del attributes[key]


def _exclude_log_correlation_attributes(handler: logging.Handler, resource: Any = None) -> None:
    """Keep the log injection fields out of the OTLP log record built by the handler.

    The LogRecord is shared with the application's other handlers, so the fields are dropped from the
    attributes the handler builds rather than from the record: stdout handlers still format them.
    The SDK's LoggingHandler has built its attributes with _get_attributes since 1.15. If a later version drops
    it, the fields are exported again as extra attributes next to the record's own trace context.
    """
    get_attributes = getattr(handler, "_get_attributes", None)
    if get_attributes is None:
        log.debug("OpenTelemetry LoggingHandler has no _get_attributes, log injection fields stay in OTLP records")
        return

    resource_values = _resource_correlation_values(resource)

    def _get_attributes(record: logging.LogRecord) -> dict[str, Any]:
        # The SDK builds a new dict for every record, so it can be changed in place.
        attributes: dict[str, Any] = get_attributes(record)
        # Drop only the dd.* fields that duplicate what log injection set for this record.
        _drop_injected_duplicates(attributes, resource_values)
        return attributes

    setattr(handler, "_get_attributes", _get_attributes)


def _configure_otlp_handler(preexisting_handler_ids: set[int], resource: Any = None) -> None:
    """Configure the OTLP logs handler that ``_init_logging`` just added: attach the self-telemetry filter and keep
    the log injection fields out of the records it exports.

    Only the newly added handler is filtered (found by diffing against ``preexisting_handler_ids``),
    leaving application-configured handlers untouched. The filter binds to the handler instance, so it
    persists when the OpenTelemetry SDK re-adds that same instance after ``logging.basicConfig`` (the
    one reconfiguration API the SDK patches; ``dictConfig``/``fileConfig`` are not).
    """
    try:
        from opentelemetry.sdk._logs import LoggingHandler
    except ImportError:
        return

    telemetry_filter = _SelfTelemetryLogFilter()
    for handler in logging.getLogger().handlers:
        if isinstance(handler, LoggingHandler) and id(handler) not in preexisting_handler_ids:
            handler.addFilter(telemetry_filter)
            _exclude_log_correlation_attributes(handler, resource)


def _prepare_agentless_export(endpoint_env_var: str, headers_env_var: str, protocol: str, signal: str) -> None:
    """Set up a direct-to-intake OTLP export, or warn when it cannot work."""
    if not _targets_agentless_intake(endpoint_env_var):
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
    configured = configured_otel_setting(headers_env_var) or configured_otel_setting("OTEL_EXPORTER_OTLP_HEADERS") or ""
    if "dd-api-key" in configured.lower():
        return
    api_key_header = f"dd-api-key={agentless_config.api_key}"
    env[headers_env_var] = f"{configured},{api_key_header}" if configured else api_key_header


def _initialize_logging(exporter_class, protocol, resource):
    """Configures and sets up the OpenTelemetry Logs exporter."""
    try:
        from opentelemetry.sdk._configuration import _init_logging

        export_otlp_exporter_settings("LOGS")
        # Ensure logs exporter is configured to send payloads to a Datadog Agent.
        _prepare_agentless_export(
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "OTEL_EXPORTER_OTLP_LOGS_HEADERS", protocol, "logs"
        )
        if "OTEL_EXPORTER_OTLP_ENDPOINT" not in env and "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT" not in env:
            env["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"] = otel_config.exporter.LOGS_ENDPOINT
        preexisting_handler_ids = {id(handler) for handler in logging.getLogger().handlers}
        _init_logging({protocol: exporter_class}, resource=resource)
        # Stop the OTLP logs handler ddtrace just installed from capturing and re-exporting ddtrace's
        # own log records (and the OpenTelemetry exporter's), which would create a self-amplifying loop,
        # and from repeating the log injection fields the OTLP record already carries.
        _configure_otlp_handler(preexisting_handler_ids, resource)
        return True
    except ImportError as e:
        log.warning(
            "The installed OpenTelemetry SDK is missing required components: %s. "
            "Logging exporter not initialized. Please file an issue at github.com/Datadog/dd-trace-py.",
            str(e),
        )
        return False

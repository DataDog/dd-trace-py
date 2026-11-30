"""Whether agentless log submission applies.

Used by the tracer and by the Test Optimization pytest plugin, so it reads only ddtrace.internal
settings, not the tracer's configuration.
"""

from ddtrace.internal.settings._agentless import config as agentless_config
from ddtrace.internal.settings._otel_remapper import parse_otel_env
from ddtrace.internal.telemetry import get_config
from ddtrace.internal.utils.formats import asbool


def otel_logs_enabled() -> bool:
    """Whether OpenTelemetry log export is enabled, resolved as the tracer's configuration resolves it.

    The tracer's configuration reports this setting to telemetry, so it is not reported here.
    """
    enabled = get_config(
        "DD_LOGS_OTEL_ENABLED", False, asbool, ["OTEL_LOGS_EXPORTER", "OTEL_SDK_DISABLED"], report_telemetry=False
    )
    # OTEL_SDK_DISABLED=true turns OpenTelemetry log export off even when DD_LOGS_OTEL_ENABLED is true.
    return bool(enabled) and parse_otel_env("OTEL_SDK_DISABLED")[1] != "False"


def log_submission_requested() -> bool:
    """Whether agentless log submission is requested and not left to OpenTelemetry.

    DD_AGENTLESS_ENABLED alone leaves logs to OpenTelemetry, which exports them agentlessly too,
    whereas an explicit DD_AGENTLESS_LOG_SUBMISSION_ENABLED wins over it, as in dd-trace-js.
    """
    if not agentless_config.log_submission:
        return False
    if agentless_config._log_submission is True:
        return True
    return not otel_logs_enabled()

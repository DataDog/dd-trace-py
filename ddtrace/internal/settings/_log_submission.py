"""Whether agentless log submission applies.

Used by the tracer and by the Test Optimization pytest plugin, so it reads only ddtrace.internal
settings, not the tracer's configuration.
"""

from ddtrace.internal.settings._agentless import config as agentless_config
from ddtrace.internal.settings._otel_remapper import parse_otel_env
from ddtrace.internal.telemetry import get_config
from ddtrace.internal.utils.formats import asbool


def resolve_otel_logs_enabled(report_telemetry: bool = True) -> tuple[bool, bool]:
    """Resolve DD_LOGS_OTEL_ENABLED from the environment only.

    Returns whether OpenTelemetry log export is enabled once OTEL_SDK_DISABLED is applied, and
    whether OTEL_SDK_DISABLED=true turned off a setting that was otherwise enabled: the tracer's
    configuration warns about and reports that override to telemetry, together with
    DD_METRICS_OTEL_ENABLED, so it needs the pre-override value as well.
    """
    enabled = bool(
        get_config(
            "DD_LOGS_OTEL_ENABLED",
            False,
            asbool,
            ["OTEL_LOGS_EXPORTER", "OTEL_SDK_DISABLED"],
            report_telemetry=report_telemetry,
        )
    )
    # OTEL_SDK_DISABLED=true turns OpenTelemetry log export off even when DD_LOGS_OTEL_ENABLED is true.
    sdk_disabled = parse_otel_env("OTEL_SDK_DISABLED")[1] == "False"
    return enabled and not sdk_disabled, enabled and sdk_disabled


def otel_logs_enabled() -> bool:
    """Whether OpenTelemetry log export is enabled, resolved as the tracer's configuration resolves it.

    The tracer's configuration reports this setting to telemetry, so it is not reported here.
    """
    return resolve_otel_logs_enabled(report_telemetry=False)[0]


def log_submission_requested() -> bool:
    """Whether agentless log submission is requested and not left to OpenTelemetry.

    DD_AGENTLESS_ENABLED alone leaves logs to OpenTelemetry, which exports them agentlessly too,
    whereas an explicit DD_AGENTLESS_LOG_SUBMISSION_ENABLED wins over it, as in dd-trace-js.
    """
    if not agentless_config.log_submission:
        return False
    if agentless_config.log_submission_explicit is True:
        return True
    return not otel_logs_enabled()

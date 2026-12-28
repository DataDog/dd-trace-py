import functools
from typing import TYPE_CHECKING
from typing import Any
from typing import Callable
from typing import Literal
from typing import Optional

from ddtrace.appsec import _constants
from ddtrace.appsec._utils import Telemetry_result
from ddtrace.internal import telemetry
from ddtrace.internal.constants import Constant_Class
import ddtrace.internal.logger as ddlogger
from ddtrace.internal.security._deduplications import deduplication
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.telemetry.constants import TELEMETRY_LOG_LEVEL
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE


if TYPE_CHECKING:
    # Avoid eagerly loading libddwaf at startup when AppSec is disabled.
    from ddtrace.appsec._ddwaf import DDWaf_info
    from ddtrace.appsec._ddwaf import _observator


UNKNOWN_VERSION: str = "unknown"

BOOL_STR: tuple[str, str] = ("false", "true")
BLOCKED_STR: tuple[str, str] = ("irrelevant", "success")

logger = ddlogger.get_logger(__name__)


class WARNING_TAGS(metaclass=Constant_Class):
    TELEMETRY_LOGS = "telemetry_logs"
    TELEMETRY_METRICS = "telemetry_metrics"


# limit warnings to one per day per process
for _, tag in WARNING_TAGS:
    ddlogger.set_tag_rate_limit(tag, ddlogger.HOUR)


def _safe_metric(
    warning_tag: str, more_info: str, reraise: bool = False
) -> Callable[[Callable[..., None]], Callable[..., None]]:
    """Decorator that wraps a metric-reporting function with standardized error handling."""

    def decorator(func: Callable[..., None]) -> Callable[..., None]:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> None:
            try:
                func(*args, **kwargs)
            except Exception:
                extra = {"product": "appsec", "exec_limit": 6, "more_info": more_info}
                logger.warning(warning_tag, extra=extra, exc_info=True)
                if reraise:
                    raise

        return wrapper

    return decorator


def _send_waf_error_log(msg: str, version: str, error_level: bool) -> None:
    try:
        log_tags = {
            "waf_version": asm_config._ddwaf_version,
            "event_rules_version": version or UNKNOWN_VERSION,
        }
        level = TELEMETRY_LOG_LEVEL.ERROR if error_level else TELEMETRY_LOG_LEVEL.WARNING
        telemetry.telemetry_writer.add_log(level, msg, tags=log_tags)
    except Exception:
        extra = {"product": "appsec", "exec_limit": 6, "more_info": ":waf:error"}
        logger.warning(WARNING_TAGS.TELEMETRY_LOGS, extra=extra, exc_info=True)


@deduplication
def log_waf_error(msg: str, version: str, error_level: bool = True) -> None:
    """Send a WAF error to telemetry logs without counting it as a configuration error."""
    _send_waf_error_log(msg, version, error_level)


@deduplication
def report_error(msg: str, version: str, action: str, error_level: bool = True) -> None:
    """used for waf configuration errors"""
    # Two independent operations: log + metric. Each must not block the other.
    _send_waf_error_log(msg, version, error_level)
    try:
        tags = (
            ("waf_version", asm_config._ddwaf_version),
            ("event_rules_version", version or UNKNOWN_VERSION),
            ("action", action),
        )
        telemetry.telemetry_writer.add_count_metric(TELEMETRY_NAMESPACE.APPSEC, "waf.config_errors", 1, tags=tags)
    except Exception:
        extra = {"product": "appsec", "exec_limit": 6, "more_info": ":waf:config_errors"}
        logger.warning(WARNING_TAGS.TELEMETRY_METRICS, extra=extra, exc_info=True)


@_safe_metric(WARNING_TAGS.TELEMETRY_METRICS, ":waf:updates")
def set_waf_updates_metric(info: "DDWaf_info", success: bool) -> None:
    tags: tuple[tuple[str, str], ...] = (
        ("event_rules_version", info.version or UNKNOWN_VERSION),
        ("waf_version", asm_config._ddwaf_version),
    )

    telemetry.telemetry_writer.add_count_metric(
        TELEMETRY_NAMESPACE.APPSEC, "waf.updates", 1, tags=tags + (("success", BOOL_STR[success]),)
    )


@_safe_metric(WARNING_TAGS.TELEMETRY_METRICS, ":waf:init")
def set_waf_init_metric(info: "DDWaf_info", success: bool) -> None:
    tags: tuple[tuple[str, str], ...] = (
        ("event_rules_version", info.version or UNKNOWN_VERSION),
        ("waf_version", asm_config._ddwaf_version),
    )

    telemetry.telemetry_writer.add_count_metric(
        TELEMETRY_NAMESPACE.APPSEC, "waf.init", 1, tags=tags + (("success", BOOL_STR[success]),)
    )
    if not success:
        telemetry.telemetry_writer.add_count_metric(
            TELEMETRY_NAMESPACE.APPSEC, "waf.config_errors", 1, tags=tags + (("action", "init"),)
        )


_TYPES_AND_TAGS: dict[str, tuple[tuple[str, str], ...]] = {
    _constants.EXPLOIT_PREVENTION.TYPE.CMDI: (("rule_type", "command_injection"), ("rule_variant", "exec")),
    _constants.EXPLOIT_PREVENTION.TYPE.SHI: (("rule_type", "command_injection"), ("rule_variant", "shell")),
    _constants.EXPLOIT_PREVENTION.TYPE.LFI: (("rule_type", "lfi"),),
    _constants.EXPLOIT_PREVENTION.TYPE.SSRF: (("rule_type", "ssrf"),),
    _constants.EXPLOIT_PREVENTION.TYPE.SSRF_REQ: (("rule_type", "ssrf"), ("rule_variant", "request")),
    _constants.EXPLOIT_PREVENTION.TYPE.SSRF_RES: (("rule_type", "ssrf"), ("rule_variant", "response")),
    _constants.EXPLOIT_PREVENTION.TYPE.SQLI: (("rule_type", "sql_injection"),),
}

TAGS_STRING_LENGTH: tuple[tuple[str, str], ...] = (("truncation_reason", "1"),)
TAGS_CONTAINER_SIZE: tuple[tuple[str, str], ...] = (("truncation_reason", "2"),)
TAGS_CONTAINER_DEPTH: tuple[tuple[str, str], ...] = (("truncation_reason", "4"),)


@_safe_metric(WARNING_TAGS.TELEMETRY_METRICS, ":waf:truncations")
def report_waf_truncation(observator: "_observator") -> None:
    bitfield = 0
    if observator.string_length is not None:
        bitfield |= 1
        telemetry.telemetry_writer.add_distribution_metric(
            TELEMETRY_NAMESPACE.APPSEC, "waf.truncated_value_size", observator.string_length, TAGS_STRING_LENGTH
        )
    if observator.container_size is not None:
        bitfield |= 2
        telemetry.telemetry_writer.add_distribution_metric(
            TELEMETRY_NAMESPACE.APPSEC, "waf.truncated_value_size", observator.container_size, TAGS_CONTAINER_SIZE
        )
    if observator.container_depth is not None:
        bitfield |= 4
        telemetry.telemetry_writer.add_distribution_metric(
            TELEMETRY_NAMESPACE.APPSEC, "waf.truncated_value_size", observator.container_depth, TAGS_CONTAINER_DEPTH
        )
    if bitfield:
        telemetry.telemetry_writer.add_count_metric(
            TELEMETRY_NAMESPACE.APPSEC,
            "waf.input_truncated",
            1,
            tags=(("truncation_reason", str(bitfield)),),
        )


@_safe_metric(WARNING_TAGS.TELEMETRY_METRICS, ":waf:run_error", reraise=True)
def report_waf_run_error(error: int, rule_version: str, rule_type: Optional[str]) -> None:
    """used for waf run errors"""
    if rule_type is None:
        waf_tags = (
            ("waf_version", asm_config._ddwaf_version),
            ("event_rules_version", rule_version or UNKNOWN_VERSION),
            ("waf_error", str(error)),
        )
        telemetry.telemetry_writer.add_count_metric(TELEMETRY_NAMESPACE.APPSEC, "waf.error", 1, tags=waf_tags)
    else:
        rasp_tags = (
            ("waf_version", asm_config._ddwaf_version),
            ("event_rules_version", rule_version or UNKNOWN_VERSION),
            ("waf_error", str(error)),
        ) + _TYPES_AND_TAGS.get(rule_type, ())
        telemetry.telemetry_writer.add_count_metric(TELEMETRY_NAMESPACE.APPSEC, "rasp.error", 1, tags=rasp_tags)


@_safe_metric(WARNING_TAGS.TELEMETRY_METRICS, ":waf:request")
def set_waf_request_metrics(result: Telemetry_result) -> None:
    truncation = result.truncation
    input_truncated = bool(truncation.string_length or truncation.container_size or truncation.container_depth)
    tags_request = (
        ("event_rules_version", result.version or UNKNOWN_VERSION),
        ("waf_version", asm_config._ddwaf_version),
        ("rule_triggered", BOOL_STR[result.triggered]),
        ("request_blocked", BOOL_STR[result.blocked]),
        ("waf_timeout", BOOL_STR[bool(result.timeout)]),
        ("input_truncated", BOOL_STR[input_truncated]),
        ("waf_error", BOOL_STR[result.error < 0]),  # waf_error is a boolean in waf.requests
        ("rate_limited", BOOL_STR[result.rate_limited]),
    )

    telemetry.telemetry_writer.add_count_metric(TELEMETRY_NAMESPACE.APPSEC, "waf.requests", 1, tags=tags_request)
    rasp = result.rasp
    if rasp.sum_eval:
        for t, n in [("eval", "rasp.rule.eval"), ("match", "rasp.rule.match"), ("timeout", "rasp.timeout")]:
            for rule_type, value in getattr(rasp, t).items():
                if value:
                    tags = _TYPES_AND_TAGS.get(rule_type, ()) + (
                        ("waf_version", asm_config._ddwaf_version),
                        ("event_rules_version", result.version or UNKNOWN_VERSION),
                    )
                    if t == "match":
                        tags = tags + (("block", BLOCKED_STR[rasp.blocked]),)
                    telemetry.telemetry_writer.add_count_metric(TELEMETRY_NAMESPACE.APPSEC, n, value, tags=tags)


@_safe_metric(WARNING_TAGS.TELEMETRY_METRICS, ":api_security")
def report_api_security(route: bool, schemas: int, framework: str = "") -> None:
    if route:
        metric_name = "api_security.request.schema" if schemas > 0 else "api_security.request.no_schema"
        telemetry.telemetry_writer.add_count_metric(
            TELEMETRY_NAMESPACE.APPSEC, metric_name, 1, tags=(("framework", framework),)
        )
    else:
        telemetry.telemetry_writer.add_count_metric(
            TELEMETRY_NAMESPACE.APPSEC, "api_security.missing_route", 1, tags=(("framework", framework),)
        )


@_safe_metric(WARNING_TAGS.TELEMETRY_METRICS, ":waf:rasp_rule_skipped")
def report_rasp_skipped(
    rule_type: str, import_error: bool = False, reason: Optional[str] = None, count: int = 1
) -> None:
    skip_reason = reason if reason is not None else ("app-startup" if import_error else "out-of-request")
    tags = _TYPES_AND_TAGS.get(rule_type, ()) + (("reason", skip_reason),)
    telemetry.telemetry_writer.add_count_metric(TELEMETRY_NAMESPACE.APPSEC, "rasp.rule.skipped", count, tags=tags)


@_safe_metric(WARNING_TAGS.TELEMETRY_METRICS, ":waf:sdk.event")
def report_ato_sdk_usage(event_type: str, v2: bool = True) -> None:
    version = "v2" if v2 else "v1"
    tags = (("event_type", event_type), ("sdk_version", version))
    telemetry.telemetry_writer.add_count_metric(TELEMETRY_NAMESPACE.APPSEC, "sdk.event", 1, tags=tags)


@_safe_metric(WARNING_TAGS.TELEMETRY_METRICS, ":user_auth:missing_user_login")
def report_user_auth_missing_user_login(
    framework: str,
    event_type: Literal[
        "login_success",
        "login_failure",
        "signup",
    ],
) -> None:
    tags = (("framework", framework), ("event_type", event_type))
    telemetry.telemetry_writer.add_count_metric(
        TELEMETRY_NAMESPACE.APPSEC,
        "instrum.user_auth.missing_user_login",
        1,
        tags=tags,
    )


def _is_user_auth_value_missing(value: Any) -> bool:
    return value is None or value == ""


def report_user_auth_missing(
    framework: str,
    event_type: Literal[
        "login_success",
        "login_failure",
        "signup",
    ],
    user_id: Any,
    user_login: Any,
    report_missing_login: bool,
) -> None:
    has_no_user_login = _is_user_auth_value_missing(user_login)
    has_no_user_id = _is_user_auth_value_missing(user_id)

    if report_missing_login and has_no_user_login:
        report_user_auth_missing_user_login(framework, event_type)

    login_unavailable = not report_missing_login or has_no_user_login
    if has_no_user_id and login_unavailable:
        report_user_auth_missing_user_id(framework, event_type)


@_safe_metric(WARNING_TAGS.TELEMETRY_METRICS, ":user_auth:missing_user_id")
def report_user_auth_missing_user_id(
    framework: str,
    event_type: Literal[
        "login_success",
        "login_failure",
        "signup",
        "authenticated_request",
    ],
) -> None:
    tags = (("framework", framework), ("event_type", event_type))
    telemetry.telemetry_writer.add_count_metric(
        TELEMETRY_NAMESPACE.APPSEC,
        "instrum.user_auth.missing_user_id",
        1,
        tags=tags,
    )

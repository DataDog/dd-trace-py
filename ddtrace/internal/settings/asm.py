import math
import os.path
from platform import machine
from platform import system
import sys
from typing import Callable
from typing import Optional

from ddtrace.constants import APPSEC_ENV
from ddtrace.ext import SpanTypes
from ddtrace.internal import _libddwaf_platform
from ddtrace.internal.compat import is_at_least_py
from ddtrace.internal.compat import is_at_most_py
from ddtrace.internal.logger import get_logger
from ddtrace.internal.security._constants import ENABLED_ORIGIN
from ddtrace.internal.security._constants import LOGIN_EVENTS_MODE
from ddtrace.internal.security._constants import WAF_DEFAULTS
from ddtrace.internal.serverless import in_aws_lambda
from ddtrace.internal.settings import env
from ddtrace.internal.settings._config import config as tracer_config
from ddtrace.internal.settings._core import DDConfig


log = get_logger(__name__)


def _validate_non_negative_int(r: int) -> None:
    if r < 0:
        raise ValueError("value must be non negative")


def _parse_rasp_timeout(raw: str) -> float:
    try:
        value = float(raw)
        if math.isfinite(value) and value >= 0.0:
            return value
    except (TypeError, ValueError):
        pass
    log.warning("Invalid value for _DD_APPSEC_RASP_TIMEOUT: %r; using default %s ms", raw, WAF_DEFAULTS.RASP_TIMEOUT)
    return WAF_DEFAULTS.RASP_TIMEOUT


def _validate_percentage(r: float) -> None:
    if r < 0 or r > 100:
        raise ValueError("percentage value must be between 0 and 100")


def _parse_options(options: list[str]) -> Callable[[str], str]:
    def parse(str_in: str) -> str:
        for o in options:
            if o.startswith(str_in.lower()):
                return o
        return options[0]

    return parse


def _parse_optional_string(value: str) -> Optional[str]:
    return value if value != "" else None


def build_libddwaf_filename() -> str:
    """
    Build the filename of the libddwaf library to load.

    This is the path of the library bundled in the package, or, when the build
    did not bundle one, the SONAME for the dynamic linker to resolve.
    """
    libddwaf_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "..", "appsec", "_ddwaf", "libddwaf")
    return _libddwaf_platform.resolve_library(libddwaf_dir, system(), machine(), sys.maxsize > (1 << 32))


class ASMConfig(DDConfig):
    _asm_enabled = DDConfig.var(bool, APPSEC_ENV, default=False)
    _asm_enabled_origin = ENABLED_ORIGIN.DEFAULT
    _asm_agentic_onboarding = DDConfig.var(str, "DD_APPSEC_AGENTIC_ONBOARDING", default="")
    _asm_static_rule_file = DDConfig.var(
        Optional[str],
        "DD_APPSEC_RULES",
        default=None,
        parser=_parse_optional_string,
    )
    _asm_processed_span_types = {SpanTypes.WEB}
    _asm_http_span_types = {SpanTypes.WEB}
    _iast_enabled = tracer_config._from_endpoint.get(
        "iast_enabled", DDConfig.var(bool, "DD_IAST_ENABLED", default=False)
    )
    _iast_propagation_enabled = DDConfig.var(bool, "DD_IAST_PROPAGATION_ENABLED", default=True, private=True)
    _iast_sink_points_enabled = DDConfig.var(bool, "DD_IAST_SINK_POINTS_ENABLED", default=True, private=True)
    _iast_request_sampling = DDConfig.var(float, "DD_IAST_REQUEST_SAMPLING", default=30.0)
    _iast_debug = DDConfig.var(bool, "DD_IAST_DEBUG", default=False, private=True)
    _iast_propagation_debug = DDConfig.var(bool, "DD_IAST_PROPAGATION_DEBUG", default=False, private=True)
    _iast_telemetry_report_lvl = DDConfig.var(str, "DD_IAST_TELEMETRY_VERBOSITY", default="INFORMATION")
    _iast_truncation_max_value_length = DDConfig.var(int, "DD_IAST_TRUNCATION_MAX_VALUE_LENGTH", default=250)
    _use_metastruct_for_triggers = True
    _use_metastruct_for_iast = True

    _auto_user_instrumentation_local_mode = DDConfig.var(
        str,
        "DD_APPSEC_AUTO_USER_INSTRUMENTATION_MODE",
        default=LOGIN_EVENTS_MODE.IDENT,
        parser=_parse_options([LOGIN_EVENTS_MODE.DISABLED, LOGIN_EVENTS_MODE.IDENT, LOGIN_EVENTS_MODE.ANON]),
    )
    _auto_user_instrumentation_rc_mode: Optional[str] = None
    _auto_user_instrumentation_enabled = DDConfig.var(
        bool, "DD_APPSEC_AUTOMATED_USER_EVENTS_TRACKING_ENABLED", default=True
    )

    _user_model_login_field = DDConfig.var(str, "DD_USER_MODEL_LOGIN_FIELD", default="")
    _user_model_email_field = DDConfig.var(str, "DD_USER_MODEL_EMAIL_FIELD", default="")
    _user_model_name_field = DDConfig.var(str, "DD_USER_MODEL_NAME_FIELD", default="")
    _api_security_enabled = DDConfig.var(bool, "DD_API_SECURITY_ENABLED", default=True)
    _api_security_sample_delay = DDConfig.var(float, "DD_API_SECURITY_SAMPLE_DELAY", default=30.0)
    _api_security_parse_response_body = DDConfig.var(bool, "DD_API_SECURITY_PARSE_RESPONSE_BODY", default=True)
    # internal state of the API security Manager service.
    # updated in API Manager enable/disable
    _api_security_active = False
    _asm_libddwaf = build_libddwaf_filename()
    _asm_libddwaf_available = _libddwaf_platform.is_loadable(_asm_libddwaf, system())
    _ddwaf_version: str = "unloaded"

    _waf_timeout = DDConfig.var(
        float,
        "DD_APPSEC_WAF_TIMEOUT",
        default=WAF_DEFAULTS.TIMEOUT,
        help_type="float",
        help="Timeout in milliseconds for WAF computations",
    )
    _rasp_timeout = DDConfig.var(
        float,
        "_DD_APPSEC_RASP_TIMEOUT",
        default=WAF_DEFAULTS.RASP_TIMEOUT,
        parser=_parse_rasp_timeout,
        help_type="float",
        help="Cumulative timeout in milliseconds shared across all RASP evaluations in a request (0 for unlimited)",
    )
    _body_parsing_size_limit = DDConfig.var(
        int,
        "DD_APPSEC_BODY_PARSING_SIZE_LIMIT",
        default=10 << 20,
        help_type="int",
        help="Maximum size in bytes of the request bodies analyzed by the WAF (0 or less disables the analysis)",
    )
    _asm_deduplication_enabled = DDConfig.var(bool, "_DD_APPSEC_DEDUPLICATION_ENABLED", default=True)
    _asm_obfuscation_parameter_key_regexp = DDConfig.var(
        str, "DD_APPSEC_OBFUSCATION_PARAMETER_KEY_REGEXP", default=WAF_DEFAULTS.OBFUSCATION_PARAMETER_KEY_REGEXP
    )
    _asm_obfuscation_parameter_value_regexp = DDConfig.var(
        str, "DD_APPSEC_OBFUSCATION_PARAMETER_VALUE_REGEXP", default=WAF_DEFAULTS.OBFUSCATION_PARAMETER_VALUE_REGEXP
    )

    _iast_redaction_enabled = DDConfig.var(bool, "DD_IAST_REDACTION_ENABLED", default=True)
    _iast_redaction_name_pattern = DDConfig.var(
        str,
        "DD_IAST_REDACTION_NAME_PATTERN",
        default=r"(?i)^.*(?:p(?:ass)?w(?:or)?d|pass(?:_?phrase)?|secret|(?:api_?|private_?|"
        + r"public_?|access_?|secret_?)key(?:_?id)?|password|token|username|user_id|last.name|"
        + r"consumer_?(?:id|key|secret)|"
        + r"sign(?:ed|ature)?|auth(?:entication|orization)?)",
    )
    _iast_redaction_value_pattern = DDConfig.var(
        str,
        "DD_IAST_REDACTION_VALUE_PATTERN",
        default=r"(?i)bearer\s+[a-z0-9\._\-]+|token:[a-z0-9]{13}|password|gh[opsu]_[0-9a-zA-Z]{36}|"
        + r"ey[I-L](?:(?!ey[I-L][\w=-])[\w=-])+\.ey[I-L][\w=-]+(\.[\w.+\/=-]+)?|[\-]{5}BEGIN[a-z\s]+PRIVATE\sKEY"
        + r"[\-]{5}[^\-]+[\-]{5}END[a-z\s]+PRIVATE\sKEY|ssh-rsa\s*[a-z0-9\/\.+]{100,}",
    )
    # We never use `asm_config._iast_max_concurrent_requests` directly,
    # but we define it so it can be reported through telemetry, since it’s used from the C files.
    _iast_max_concurrent_requests = DDConfig.var(
        int,
        "DD_IAST_MAX_CONCURRENT_REQUESTS",
        default=2,
    )
    _iast_max_vulnerabilities_per_requests = DDConfig.var(
        int,
        "DD_IAST_VULNERABILITIES_PER_REQUEST",
        default=2,
    )
    _iast_lazy_taint = DDConfig.var(bool, "_DD_IAST_LAZY_TAINT", default=False)
    _iast_deduplication_enabled = DDConfig.var(bool, "DD_IAST_DEDUPLICATION_ENABLED", default=True)
    _iast_security_controls = DDConfig.var(str, "DD_IAST_SECURITY_CONTROLS_CONFIGURATION", default="")

    _iast_is_testing = False

    # default will be set to True once the feature is GA. For now it's always False
    _ep_enabled = DDConfig.var(bool, "DD_APPSEC_RASP_ENABLED", default=True)
    _ep_stack_trace_enabled = DDConfig.var(bool, "DD_APPSEC_STACK_TRACE_ENABLED", default=True)
    # for max_stack_traces, 0 == unlimited
    _ep_max_stack_traces = DDConfig.var(
        int, "DD_APPSEC_MAX_STACK_TRACES", default=2, validator=_validate_non_negative_int
    )
    # for max_stack_trace_depth, 0 == unlimited
    _ep_max_stack_trace_depth = DDConfig.var(
        int, "DD_APPSEC_MAX_STACK_TRACE_DEPTH", default=32, validator=_validate_non_negative_int
    )

    # percentage of stack trace reported on top, in case depth is larger than max_stack_trace_depth
    _ep_stack_top_percent = DDConfig.var(
        float, "DD_APPSEC_MAX_STACK_TRACE_DEPTH_TOP_PERCENT", default=75.0, validator=_validate_percentage
    )

    _iast_stack_trace_enabled = DDConfig.var(bool, "DD_IAST_STACK_TRACE_ENABLED", default=True)

    # Django ATO
    _django_include_user_name = DDConfig.var(bool, "DD_DJANGO_INCLUDE_USER_NAME", default=True)
    _django_include_user_email = DDConfig.var(bool, "DD_DJANGO_INCLUDE_USER_EMAIL", default=False)
    _django_include_user_login = DDConfig.var(bool, "DD_DJANGO_INCLUDE_USER_LOGIN", default=True)
    _django_include_user_realname = DDConfig.var(bool, "DD_DJANGO_INCLUDE_USER_REALNAME", default=False)

    # FASTAPI ASYNC
    # Timeout for the request body reading in seconds.
    _fast_api_async_body_timeout = DDConfig.var(float, "DD_FASTAPI_ASYNC_BODY_TIMEOUT_SECONDS", default=0.1)

    # DOWNSTREAM REQUESTS INSTRUMENTATION
    # sample rate for body analysis
    _dr_sample_rate = DDConfig.var(float, "DD_API_SECURITY_DOWNSTREAM_BODY_ANALYSIS_SAMPLE_RATE", default=0.5)
    # max number of downstream requests analysis  with bodies per request
    _dr_body_limit_per_request = DDConfig.var(int, "DD_API_SECURITY_MAX_DOWNSTREAM_REQUEST_BODY_ANALYSIS", default=1)

    # for tests purposes
    _asm_config_keys = [
        "_asm_enabled",
        "_asm_can_be_enabled",
        "_asm_static_rule_file",
        "_asm_obfuscation_parameter_key_regexp",
        "_asm_obfuscation_parameter_value_regexp",
        "_asm_processed_span_types",
        "_asm_http_span_types",
        "_iast_enabled",
        "_iast_request_sampling",
        "_iast_debug",
        "_iast_propagation_debug",
        "_iast_telemetry_report_lvl",
        "_iast_security_controls",
        "_iast_is_testing",
        "_iast_truncation_max_value_length",
        "_ep_enabled",
        "_use_metastruct_for_triggers",
        "_use_metastruct_for_iast",
        "_auto_user_instrumentation_local_mode",
        "_auto_user_instrumentation_rc_mode",
        "_auto_user_instrumentation_enabled",
        "_user_model_login_field",
        "_user_model_email_field",
        "_user_model_name_field",
        "_api_security_enabled",
        "_api_security_sample_delay",
        "_api_security_parse_response_body",
        "_dr_sample_rate",
        "_dr_body_limit_per_request",
        "_waf_timeout",
        "_rasp_timeout",
        "_body_parsing_size_limit",
        "_fast_api_async_body_timeout",
        "_iast_redaction_enabled",
        "_iast_redaction_name_pattern",
        "_iast_redaction_value_pattern",
        "_iast_max_concurrent_requests",
        "_iast_max_vulnerabilities_per_requests",
        "_iast_lazy_taint",
        "_iast_deduplication_enabled",
        "_ep_stack_trace_enabled",
        "_ep_max_stack_traces",
        "_ep_max_stack_trace_depth",
        "_ep_stack_top_percent",
        "_iast_stack_trace_enabled",
        "_asm_config_keys",
        "_asm_deduplication_enabled",
        "_django_include_user_name",
        "_django_include_user_email",
        "_django_include_user_login",
        "_django_include_user_realname",
    ]
    _iast_redaction_numeral_pattern = DDConfig.var(
        str,
        "DD_IAST_REDACTION_VALUE_NUMERAL",
        default=r"^[+-]?((0b[01]+)|(0x[0-9A-Fa-f]+)|(\d+\.?\d*(?:[Ee][+-]?\d+)?|\.\d+(?:[Ee][+-]"
        + r"?\d+)?)|(X\'[0-9A-Fa-f]+\')|(B\'[01]+\'))$",
    )

    # TODO(py-315): Only runtime gate for IAST version support; the native extensions are not
    # version-gated in setup.py. This bound intentionally leads requires-python in pyproject.toml, so
    # do not "resync" it downwards; 3.15 itself is still untested for IAST, tracked by issue #17843.
    # IAST supported on python 3.6 to 3.15 and never on windows
    _iast_supported: bool = (
        is_at_least_py(3, 6)
        and is_at_most_py(3, 15)
        and not (sys.platform.startswith("win") or sys.platform.startswith("cygwin"))
    )

    _rc_client_id: Optional[str] = None

    def __init__(self):
        super().__init__()

        if in_aws_lambda():
            self._asm_processed_span_types.add(SpanTypes.SERVERLESS)
            self._asm_http_span_types.add(SpanTypes.SERVERLESS)

            # Disable all features that are not supported in Lambda
            tracer_config._remote_config_enabled = False
            self._iast_supported = False

        if not self._iast_supported:
            self._iast_enabled = False

        if not self._asm_libddwaf_available:
            self._asm_enabled = False
            self._asm_can_be_enabled = False
            self._iast_enabled = False
            self._api_security_enabled = False
            self._ep_enabled = False
            self._auto_user_instrumentation_enabled = False
            self._auto_user_instrumentation_local_mode = LOGIN_EVENTS_MODE.DISABLED
            self._load_modules = False
            self._asm_rc_enabled = False
        else:
            # Is one click available?
            self._eval_asm_can_be_enabled()

    @property
    def asm_enabled_origin(self):
        if APPSEC_ENV in env:
            return ENABLED_ORIGIN.ENV
        return self._asm_enabled_origin

    def reset(self):
        """For testing purposes, reset the configuration to its default values given current environment variables."""
        self.__init__()

    def _eval_asm_can_be_enabled(self) -> None:
        self._asm_can_be_enabled = APPSEC_ENV not in env and tracer_config._remote_config_enabled
        self._load_modules = bool(self._ep_enabled and (self._asm_enabled or self._asm_can_be_enabled))
        self._asm_rc_enabled = (self._asm_enabled and tracer_config._remote_config_enabled) or self._asm_can_be_enabled
        if APPSEC_ENV in env and self._asm_enabled:
            tracer_config._trace_resource_renaming_enabled = True

    @property
    def _api_security_feature_active(self) -> bool:
        return self._asm_libddwaf_available and self._asm_enabled and self._api_security_enabled

    @property
    def _user_event_mode(self) -> str:
        if self._asm_enabled and self._auto_user_instrumentation_enabled:
            if self._auto_user_instrumentation_rc_mode is not None:
                return self._auto_user_instrumentation_rc_mode
            return self._auto_user_instrumentation_local_mode
        return LOGIN_EVENTS_MODE.DISABLED


config = ASMConfig()

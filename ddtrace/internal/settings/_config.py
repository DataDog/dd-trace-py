from __future__ import annotations

from copy import deepcopy
import re
import sys
from typing import Any
from typing import Callable
from typing import Literal
from typing import Optional
from typing import Union

from ddtrace.internal import _service_state
from ddtrace.internal import gitmetadata
from ddtrace.internal.constants import _PROPAGATION_BEHAVIOR_DEFAULT
from ddtrace.internal.constants import _PROPAGATION_BEHAVIOR_IGNORE
from ddtrace.internal.constants import _PROPAGATION_STYLE_DEFAULT
from ddtrace.internal.constants import _PROPAGATION_STYLE_NONE
from ddtrace.internal.constants import DEFAULT_BUFFER_SIZE
from ddtrace.internal.constants import DEFAULT_MAX_PAYLOAD_SIZE
from ddtrace.internal.constants import DEFAULT_PROCESSING_INTERVAL
from ddtrace.internal.constants import DEFAULT_REUSE_CONNECTIONS
from ddtrace.internal.constants import DEFAULT_SAMPLING_RATE_LIMIT
from ddtrace.internal.constants import DEFAULT_SERVICE_NAME
from ddtrace.internal.constants import DEFAULT_TIMEOUT
from ddtrace.internal.constants import PROPAGATION_STYLE_ALL
from ddtrace.internal.evp_proxy.constants import DEFAULT_EVP_EVENT_SIZE_LIMIT
from ddtrace.internal.evp_proxy.constants import DEFAULT_EVP_PAYLOAD_SIZE_LIMIT
from ddtrace.internal.logger import get_log_injection_state
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native import config as _native_config
from ddtrace.internal.serverless import in_aws_lambda
from ddtrace.internal.serverless import in_azure_function
from ddtrace.internal.serverless import in_gcp_function
from ddtrace.internal.settings import env
from ddtrace.internal.settings._agent import config as agent_config
from ddtrace.internal.settings._agentless import AgentlessConfig
from ddtrace.internal.settings._otel_remapper import is_unset_exporter_list
from ddtrace.internal.settings._otel_remapper import parse_otel_env
from ddtrace.internal.telemetry import get_config as _get_config
from ddtrace.internal.telemetry import telemetry_writer
from ddtrace.internal.telemetry import validate_and_report_otel_metrics_exporter_enabled
from ddtrace.internal.telemetry import validate_otel_envs
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE
from ddtrace.internal.utils.cache import cachedmethod
from ddtrace.internal.utils.deprecations import DDTraceDeprecationWarning
from ddtrace.internal.utils.deprecations import deprecate
from ddtrace.internal.utils.formats import asbool
from ddtrace.internal.utils.formats import parse_tags_str

from ._inferred_base_service import detect_service
from .endpoint_config import fetch_config_from_endpoint
from .http import HttpConfig
from .integration import IntegrationConfig


log = get_logger(__name__)

ENDPOINT_FETCHED_CONFIG = fetch_config_from_endpoint()
DEFAULT_SERVICE_KEYS = frozenset(["_default_service", "_default_service_worker", "_default_service_producer"])

DD_TRACE_OBFUSCATION_QUERY_STRING_REGEXP_DEFAULT = (
    r"(?i)"
    r"(?:"  # JSON-ish leading quote
    r'(?:"|%22)?'
    r")"
    r"(?:"  # common keys"
    r"(?:old[-_]?|new[-_]?)?p(?:ass)?w(?:or)?d(?:1|2)?"  # pw, password variants
    r"|pass(?:[-_]?phrase)?"  # pass, passphrase variants
    r"|secret"
    r"|(?:"  # key, key_id variants
    r"api[-_]?"
    r"|private[-_]?"
    r"|public[-_]?"
    r"|access[-_]?"
    r"|secret[-_]?"
    r"|app(?:lica"
    r"tion)?[-_]?"
    r")key(?:[-_]?id)?"
    r"|token"
    r"|consumer[-_]?(?:id|key|secret)"
    r"|sign(?:ed|ature)?"
    r"|auth(?:entication|orization)?"
    r")"
    r"(?:"
    # '=' query string separator, plus value til next '&' separator
    r"(?:\s|%20)*(?:=|%3D)[^&]+"
    # JSON-ish '": "somevalue"', key being handled with case above, without the opening '"'
    r'|(?:"|%22)'  # closing '"' at end of key
    r"(?:\s|%20)*(?::|%3A)(?:\s|%20)*"  # ':' key-value separator, with surrounding spaces
    r'(?:"|%22)'  # opening '"' at start of value
    r'(?:%2[^2]|%[^2]|[^"%])+'  # value
    r'(?:"|%22)'  # closing '"' at end of value
    r")"
    r"|(?:"  # other common secret values
    r"bearer(?:\s|%20)+[a-z0-9._\-]+"
    r"|token(?::|%3A)[a-z0-9]{13}"
    r"|gh[opsu]_[0-9a-zA-Z]{36}"
    r"|(^|[^\w%-]|%[0-9a-f]{2})ey[I-L][\w-]+(?:=|%3D)*\.ey[I-L][\w-]+(?:=|%3D)*"
    r"(?:\.(?:[\w.+/=-]|%3D|%2F|%2B)+)?"
    r"|-{5}BEGIN(?:[a-z\s]|%20)+PRIVATE(?:\s|%20)KEY-{5}[^\-]+-{5}END"
    r"(?:[a-z\s]|%20)+PRIVATE(?:\s|%20)KEY(?:-{5})?(?:\n|%0A)?"
    r"|(?:ssh-(?:rsa|dss)|ecdsa-[a-z0-9]+-[a-z0-9]+)(?:\s|%20|%09)+(?:[a-z0-9/.+]"
    r"|%2F|%5C|%2B){100,}(?:=|%3D)*(?:(?:\s|%20|%09)+[a-z0-9._-]+)?"
    r")"
)

# All integration config names must be set here.
# This allows users to set integration configs before an integration is patched.
INTEGRATION_CONFIGS = frozenset(
    {
        "claude_agent_sdk",
        "pyodbc",
        "dramatiq",
        "flask",
        "aws_sdk_bedrock_runtime",
        "google_genai",
        "google_adk",
        "urllib3",
        "subprocess",
        "kafka",
        "futures",
        "unittest",
        "falcon",
        "langgraph",
        "litellm",
        "llama_index",
        "test_visibility",
        "redis",
        "mako",
        "sqlite3",
        "aws_durable_execution_sdk_python",
        "aws_lambda",
        "gevent",
        "sanic",
        "snowflake",
        "pymemcache",
        "azure_cosmos",
        "azure_eventhubs",
        "azure_functions",
        "azure_servicebus",
        "protobuf",
        "aiohttp_jinja2",
        "pymongo",
        "vertica",
        "rq_worker",
        "elasticsearch",
        "sqlalchemy",
        "langchain",
        "pymysql",
        "psycopg",
        "graphql",
        "aiomysql",
        "pyramid",
        "dbapi2",
        "vertexai",
        "cherrypy",
        "flask_cache",
        "grpc",
        "aiohttp_client",
        "loguru",
        "pytest",
        "bottle",
        "selenium",
        "kombu",
        "sqlite",
        "structlog",
        "celery",
        "coverage",
        "mysqldb",
        "pynamodb",
        "anthropic",
        "aiopg",
        "dogpile_cache",
        "pylibmc",
        "httpx",
        "httpx2",
        "httplib",
        "rq",
        "jinja2",
        "aredis",
        "algoliasearch",
        "asgi",
        "tornado",
        "avro",
        "fastapi",
        "consul",
        "asyncio",
        "requests",
        "logbook",
        "genai",
        "openai",
        "elevenlabs",
        "crewai",
        "pydantic_ai",
        "vllm",
        "logging",
        "boto",
        "mariadb",
        "aio_pika",
        "aiohttp",
        "wsgi",
        "botocore",
        "rediscluster",
        "asyncpg",
        "django",
        "aiobotocore",
        "pytest_bdd",
        "starlette",
        "valkey",
        "molten",
        "mysql",
        "grpc_server",
        "grpc_client",
        "grpc_aio_client",
        "grpc_aio_server",
        "yaaredis",
        "openai_agents",
        "mcp",
        "mlflow",
        "pytorch",
        "ray",
        "aiokafka",
        "google_cloud_pubsub",
        "mistralai",
        "typesafe",
    }
)


def _integration_default_service_names_from_config(int_config: IntegrationConfig) -> set[str]:
    names: set[str] = set()
    for attribute in DEFAULT_SERVICE_KEYS:
        if value := int_config.get(attribute):
            names.add(value)
    return names


def _parse_propagation_styles(styles_str: str) -> Optional[list[str]]:
    """Helper to parse http propagation extract/inject styles via env variables.

    The expected format is::

        <style>[,<style>...]

    The allowed values are:

    - "datadog"
    - "b3multi"
    - "b3" (formerly 'b3 single header')
    - "tracecontext"
    - "baggage"
    - "none"

    The default value is ``"datadog,tracecontext,baggage"``.

    Examples::

        # Extract and inject b3 headers:
        DD_TRACE_PROPAGATION_STYLE="b3multi"

        # Disable header propagation:
        DD_TRACE_PROPAGATION_STYLE="none"

        # Extract trace context from "x-datadog-*" or "x-b3-*" headers from upstream headers
        DD_TRACE_PROPAGATION_STYLE_EXTRACT="datadog,b3multi"

        # Inject the "b3: *" header into downstream requests headers
        DD_TRACE_PROPAGATION_STYLE_INJECT="b3"
    """
    styles = []
    for style in styles_str.split(","):
        style = style.strip().lower()
        # None has no propagator so we pull it out
        if not style or style == _PROPAGATION_STYLE_NONE:
            continue
        if style not in PROPAGATION_STYLE_ALL:
            log.warning("Unknown DD_TRACE_PROPAGATION_STYLE: %r, allowed values are %r", style, PROPAGATION_STYLE_ALL)
            continue
        styles.append(style)
    return styles


# Borrowed from: https://stackoverflow.com/questions/20656135/python-deep-merge-dictionary-data#20666342
def _deepmerge(source: dict[str, Any], destination: dict[str, Any]) -> dict[str, Any]:
    """
    Merge the first provided ``dict`` into the second.

    :param dict source: The ``dict`` to merge into ``destination``
    :param dict destination: The ``dict`` that should get updated
    :rtype: dict
    :returns: ``destination`` modified
    """
    for key, value in source.items():
        if isinstance(value, dict):
            # get node or create one
            node = destination.setdefault(key, {})
            _deepmerge(value, node)
        else:
            destination[key] = value

    return destination


def get_error_ranges(error_range_str: str) -> list[tuple[int, int]]:
    error_ranges = []
    error_range_str = error_range_str.strip()
    error_ranges_str = error_range_str.split(",")
    for error_range in error_ranges_str:
        values = error_range.split("-")
        try:
            # Note: mypy does not like variable type changing
            values = [int(v) for v in values]  # type: ignore[misc]
        except ValueError:
            log.exception("Error status codes was not a number %s", values)
            continue
        error_range = (min(values), max(values))  # type: ignore[assignment]
        error_ranges.append(error_range)
    return error_ranges  # type: ignore[return-value]


def _warn_datadog_trace_protocol_settings_ignored() -> None:
    """Warn about the Datadog trace protocol settings, which DD_SDK_MODE=otel ignores to export traces over OTLP."""
    ignored = [
        name
        for name, value in (
            ("DD_TRACE_AGENT_PROTOCOL_VERSION", agent_config._trace_agent_protocol_version),
            ("DD_TRACE_API_VERSION", agent_config._trace_api_version),
        )
        if value
    ]
    if ignored:
        # A single warning, because ddtrace rate-limits repeated logs from the same call site.
        log.warning(
            "Ignoring %s: DD_SDK_MODE=otel exports traces over OTLP, and the settings of the Datadog trace protocol "
            "are not supported in OpenTelemetry mode.",
            " and ".join(ignored),
        )


def _warn_tracing_enabled_with_otel_sdk_disabled(otel_tracing_api_enabled: bool, otel_semantics_enabled: bool) -> None:
    """Warn that DD_TRACE_ENABLED=true turns tracing back on in OpenTelemetry mode, after OTEL_SDK_DISABLED=true.

    The mode still sets the defaults of the trace exporter and semantics, so the warning says how traces are exported.
    """
    log.warning(
        "DD_SDK_MODE=otel, OTEL_SDK_DISABLED=true and DD_TRACE_ENABLED=true are set together, which is not supported: "
        "tracing is enabled, but %s disabled. Traces are exported %s, with %s semantics.",
        "OpenTelemetry metrics and logs are"
        if otel_tracing_api_enabled
        else "the OpenTelemetry tracing API, metrics and logs are",
        "over OTLP" if agent_config.trace_otlp_export_enabled else "with the Datadog protocol",
        "OpenTelemetry" if otel_semantics_enabled else "Datadog",
    )


def _report_otel_sdk_disabled_overrides(dd_envs: list[str], otel_value: str) -> None:
    """Warn that OTEL_SDK_DISABLED=true disabled dd_envs, and report their effective values to telemetry."""
    # A single warning, because ddtrace rate-limits repeated logs from the same call site.
    log.warning("%s enabled, but OTEL_SDK_DISABLED is true. These features stay disabled.", " and ".join(dd_envs))
    for dd_env in dd_envs:
        # OpenTelemetry configurations always report the raw value
        telemetry_writer.add_configuration(dd_env, otel_value, "otel_env_var")


_ConfigSource = Literal["default", "env_var", "code", "remote_config"]
_JSONType = Union[None, int, float, str, bool, list["_JSONType"], dict[str, "_JSONType"]]


class _ConfigItem:
    """Configuration item that tracks the value of a setting, and where it came from."""

    def __init__(
        self,
        default: Union[_JSONType, Callable[[], _JSONType]],
        envs: list[str],
        modifier: Callable[[str], Any],
        otel_env: Optional[Union[str, list[str]]] = None,
    ) -> None:
        # _ConfigItem._name is only used in __repr__ and instrumentation telemetry
        self._name = envs[0]
        self._env_value: _JSONType = None
        self._code_value: _JSONType = None
        self._rc_value: _JSONType = None
        if callable(default):
            self._default_value = default()
        else:
            self._default_value = default
        self._envs = envs

        val = _get_config(envs, self._default_value, modifier, otel_env)
        if val is not self._default_value:
            self._env_value = val

    def set_value(self, value: Any, source: _ConfigSource) -> None:
        if source == "code":
            self._code_value = value
        elif source == "remote_config":
            self._rc_value = value
        else:
            log.warning("Invalid source: %s", source)
        telemetry_writer.add_configuration(self._name, self.value(), self.source())

    def value(self) -> _JSONType:
        if self._rc_value is not None:
            return self._rc_value
        if self._code_value is not None:
            return self._code_value
        if self._env_value is not None:
            return self._env_value
        return self._default_value

    def source(self) -> _ConfigSource:
        if self._rc_value is not None:
            return "remote_config"
        if self._code_value is not None:
            return "code"
        if self._env_value is not None:
            return "env_var"
        return "default"

    def __repr__(self) -> str:
        return (
            f"<{self.__class__.__name__} name={self._name} default={self._default_value} "
            f"env_value={self._env_value} user_value={self._code_value} remote_config_value={self._rc_value}>"
        )


def _default_config() -> dict[str, _ConfigItem]:
    return {
        "_trace_sampling_rules": _ConfigItem(
            default=lambda: "",
            envs=["DD_TRACE_SAMPLING_RULES"],
            otel_env="OTEL_TRACES_SAMPLER",
            modifier=str,
        ),
        "_logs_injection": _ConfigItem(
            default=True,
            envs=["DD_LOGS_INJECTION"],
            modifier=get_log_injection_state,
        ),
        "_trace_http_header_tags": _ConfigItem(
            default=lambda: {},
            envs=["DD_TRACE_HEADER_TAGS"],
            modifier=parse_tags_str,
        ),
        "tags": _ConfigItem(
            default=lambda: {},
            envs=["DD_TAGS"],
            otel_env="OTEL_RESOURCE_ATTRIBUTES",
            modifier=lambda x: gitmetadata.clean_tags(parse_tags_str(x)),
        ),
        "_tracing_enabled": _ConfigItem(
            default=True,
            envs=["DD_TRACE_ENABLED"],
            # OTEL_SDK_DISABLED=true takes precedence over OTEL_TRACES_EXPORTER.
            otel_env=["OTEL_TRACES_EXPORTER", "OTEL_SDK_DISABLED"],
            modifier=asbool,
        ),
        "_data_streams_enabled": _ConfigItem(
            default=False,
            envs=["DD_DATA_STREAMS_ENABLED"],
            modifier=asbool,
        ),
        "_llmobs_enabled": _ConfigItem(
            default=False,
            envs=["DD_LLMOBS_ENABLED"],
            modifier=asbool,
        ),
        "_llmobs_ml_app": _ConfigItem(
            default=None,
            envs=["DD_LLMOBS_ML_APP"],
            modifier=lambda x: x,
        ),
        "_llmobs_sample_rate": _ConfigItem(
            default=1.0,
            envs=["DD_LLMOBS_SAMPLE_RATE"],
            modifier=float,
        ),
        "_llmobs_sampling_rules": _ConfigItem(
            default=lambda: "",
            envs=["DD_LLMOBS_SAMPLING_RULES"],
            modifier=str,
        ),
    }


class Config:
    """Configuration object that exposes an API to set and retrieve
    global settings for each integration. All integrations must use
    this instance to register their defaults, so that they're public
    available and can be updated by users.
    """

    class _HTTPServerConfig:
        _error_statuses: str = _get_config("DD_TRACE_HTTP_SERVER_ERROR_STATUSES", "500-599")
        _error_ranges: list[tuple[int, int]] = get_error_ranges(_error_statuses)

        @property
        def error_statuses(self) -> str:
            return self._error_statuses

        @error_statuses.setter
        def error_statuses(self, value: str) -> None:
            self._error_statuses = value
            self._error_ranges = get_error_ranges(value)
            # Mypy can't catch cached method's invalidate()
            self.is_error_code.cache_clear()  # type: ignore[attr-defined]

        @property
        def error_ranges(self) -> list[tuple[int, int]]:
            return self._error_ranges

        @cachedmethod()
        def is_error_code(self, status_code: int) -> bool:
            """Returns a boolean representing whether or not a status code is an error code."""
            for error_range in self.error_ranges:
                if error_range[0] <= status_code <= error_range[1]:
                    return True
            return False

    class _HTTPClientConfig(_HTTPServerConfig):
        # Same behavior as the server configuration, with its own environment variable and default.
        _error_statuses: str = _get_config("DD_TRACE_HTTP_CLIENT_ERROR_STATUSES", "400-499")
        _error_ranges: list[tuple[int, int]] = get_error_ranges(_error_statuses)

    def __init__(self) -> None:
        # Must validate Otel configurations before creating the config object.
        validate_otel_envs()

        # Must come before _integration_configs due to __setattr__
        self._from_endpoint = ENDPOINT_FETCHED_CONFIG
        self._config = _default_config()

        # Use a dict as underlying storing mechanism for integration configs
        self._integration_configs: dict[str, IntegrationConfig] = {}
        # Union of `_default_service*` string values from integrations registered via `_add`.
        self._integration_default_services: frozenset[str] = frozenset()

        # The agent configuration reads DD_SDK_MODE, as it needs it first, and telemetry reports it with the agent
        # configuration: an invalid value as it is set, and "otel" for the "opentelemetry" alias
        self._sdk_mode = agent_config.sdk_mode
        # The raw value is "datadog" or "otel" when it is valid, and an invalid value as it is set. The warning is
        # logged here rather than in the agent configuration, which is built before ddtrace configures its logger, so
        # that it honors DD_TRACE_LOG_FILE and the log level.
        if agent_config._sdk_mode not in ("datadog", "otel"):
            log.warning(
                "DD_SDK_MODE is set to the invalid value %r. Valid values are 'datadog' and 'otel' (or its alias "
                "'opentelemetry'). Using 'datadog'.",
                agent_config._sdk_mode,
            )

        self._debug_mode = _get_config("DD_TRACE_DEBUG", False, asbool, "OTEL_LOG_LEVEL")
        self._startup_logs_enabled = _get_config("DD_TRACE_STARTUP_LOGS", True, asbool)

        agentless = AgentlessConfig()
        self._dd_api_key = agentless.api_key
        self._dd_site = agentless.site
        self._agentless_enabled = agentless.enabled
        for _name, _value, _origin in agentless.reported_configuration():
            telemetry_writer.add_configuration(_name, _value, _origin)

        self._dd_app_key = _get_config("DD_APP_KEY", report_telemetry=False)

        self._trace_rate_limit: int = _get_config("DD_TRACE_RATE_LIMIT", DEFAULT_SAMPLING_RATE_LIMIT, int)
        if self._trace_rate_limit != DEFAULT_SAMPLING_RATE_LIMIT and self._trace_sampling_rules in ("", "[]"):
            log.warning(
                "DD_TRACE_RATE_LIMIT is set to %s and DD_TRACE_SAMPLING_RULES is not set. "
                "Tracer rate limiting is only applied to spans that match tracer sampling rules. "
                "All other spans will be rate limited by the Datadog Agent via DD_APM_MAX_TPS.",
                self._trace_rate_limit,
            )
        self._partial_flush_enabled = _get_config("DD_TRACE_PARTIAL_FLUSH_ENABLED", True, asbool)
        partial_flush_min_spans = _get_config("DD_TRACE_PARTIAL_FLUSH_MIN_SPANS", 300, int)
        if partial_flush_min_spans < 1:
            log.warning("DD_TRACE_PARTIAL_FLUSH_MIN_SPANS must be >= 1, defaulting to 1")
            self._partial_flush_min_spans = 1
        else:
            self._partial_flush_min_spans = partial_flush_min_spans

        self._http = HttpConfig(header_tags=self._trace_http_header_tags)
        self._remote_config_enabled = _get_config("DD_REMOTE_CONFIGURATION_ENABLED", True, asbool)
        self._remote_config_poll_interval = _get_config("DD_REMOTE_CONFIG_POLL_INTERVAL_SECONDS", 5.0, float)
        self._trace_api = _get_config("DD_TRACE_API_VERSION")
        if self._trace_api == "v0.3":
            log.error(
                "Setting DD_TRACE_API_VERSION to ``v0.3`` is not supported. The default ``v0.5`` format will be used.",
            )
        if self._sdk_mode == "otel" and agent_config.trace_otlp_export_enabled:
            _warn_datadog_trace_protocol_settings_ignored()
        self._trace_writer_buffer_size = _get_config("DD_TRACE_WRITER_BUFFER_SIZE_BYTES", DEFAULT_BUFFER_SIZE, int)
        self._trace_writer_payload_size = _get_config(
            "DD_TRACE_WRITER_MAX_PAYLOAD_SIZE_BYTES", DEFAULT_MAX_PAYLOAD_SIZE, int
        )
        self._trace_writer_interval_seconds = _get_config(
            "DD_TRACE_WRITER_INTERVAL_SECONDS", DEFAULT_PROCESSING_INTERVAL, float
        )
        self._trace_writer_connection_reuse = _get_config(
            "DD_TRACE_WRITER_REUSE_CONNECTIONS", DEFAULT_REUSE_CONNECTIONS, asbool
        )
        self._trace_writer_log_err_payload = _get_config("_DD_TRACE_WRITER_LOG_ERROR_PAYLOADS", False, asbool)
        # Opt in to NativeTraceBuffer, which hands buffering and flush scheduling to libdatadog
        # instead of running them from a Python periodic thread. Internal while it is under test.
        self._trace_native_buffer_enabled = _get_config("_DD_TRACE_NATIVE_BUFFER_ENABLED", False, asbool)

        # TODO: Remove the configurations below. ddtrace.internal.agent.config should be used instead.
        self._trace_agent_url = _get_config("DD_TRACE_AGENT_URL")
        self._agent_timeout_seconds = _get_config("DD_TRACE_AGENT_TIMEOUT_SECONDS", DEFAULT_TIMEOUT, float)

        self._span_traceback_max_size: int = _get_config("DD_TRACE_SPAN_TRACEBACK_MAX_SIZE", 30, int)

        self._client_ip_header = _get_config("DD_TRACE_CLIENT_IP_HEADER")
        self._retrieve_client_ip = _get_config("DD_TRACE_CLIENT_IP_ENABLED", False, asbool)

        self._propagation_http_baggage_enabled = _get_config("DD_TRACE_PROPAGATION_HTTP_BAGGAGE_ENABLED", False, asbool)

        self.env = _get_config("DD_ENV", self.tags.get("env"))
        self.service: Optional[str] = _get_config(
            "DD_SERVICE", self.tags.get("service", None), otel_env="OTEL_SERVICE_NAME"
        )

        self._inferred_base_service = detect_service(sys.argv)

        self._otel_trace_semantics_enabled = agent_config.trace_otel_semantics_enabled
        # Telemetry reports the settings of the agent configuration as they are set, so the semantics are unset unless
        # DD_TRACE_OTEL_SEMANTICS_ENABLED is: report the value that the agent configuration resolved from the mode
        telemetry_writer.add_configuration(
            "DD_TRACE_OTEL_SEMANTICS_ENABLED",
            self._otel_trace_semantics_enabled,
            agent_config.value_source("DD_TRACE_OTEL_SEMANTICS_ENABLED"),
            agent_config.config_id("DD_TRACE_OTEL_SEMANTICS_ENABLED"),
        )

        # Mirrors ddtrace.internal.schema's span-service-name-schema resolution
        # (v0 vs v1) without importing that package, which would recreate the
        # _config -> schema -> span_attribute_schema -> _config circular import.
        _span_service_name_schema_version = env.get("DD_TRACE_SPAN_ATTRIBUTE_SCHEMA", default="v0")
        if self._otel_trace_semantics_enabled:
            _span_service_name_schema_version = "v0"
        elif _span_service_name_schema_version not in ("v0", "v1"):
            _span_service_name_schema_version = "v0"
        if _span_service_name_schema_version == "v0" and not asbool(
            env.get("DD_TRACE_REMOVE_INTEGRATION_SERVICE_NAMES_ENABLED", default=False)
        ):
            default_span_service_name = self._inferred_base_service or None
        else:
            default_span_service_name = self._inferred_base_service or DEFAULT_SERVICE_NAME

        self._is_user_provided_service = self.service is not None
        _service_state.set_is_user_provided_service(self._is_user_provided_service)

        if self.service is None and in_aws_lambda():
            self.service = _get_config("AWS_LAMBDA_FUNCTION_NAME", default_span_service_name)
        if self.service is None and in_gcp_function():
            self.service = _get_config(["K_SERVICE", "FUNCTION_NAME"], default_span_service_name)
        if self.service is None and in_azure_function():
            self.service = _get_config("WEBSITE_SITE_NAME", default_span_service_name)
        if self.service is None and default_span_service_name:
            self.service = _get_config("DD_SERVICE", default_span_service_name)

        self._extra_services: set[str] = set()
        self.version = _get_config("DD_VERSION", self.tags.get("version"))
        self._http_server = self._HTTPServerConfig()
        self._http_client = self._HTTPClientConfig()

        self._extra_services_sent: set[str] = set()
        self._extra_services_queue = None
        if self._remote_config_enabled and not in_aws_lambda():
            # lazy load slow import
            from ddtrace.internal.ipc import SharedStringFile

            self._extra_services_queue = SharedStringFile()

        self._unparsed_service_mapping = _get_config("DD_SERVICE_MAPPING", "")
        self.service_mapping = parse_tags_str(self._unparsed_service_mapping)

        # The service tag corresponds to span.service and should not be
        # included in the global tags.
        if self.service and "service" in self.tags:
            del self.tags["service"]

        # The version tag should not be included on all spans.
        if self.version and "version" in self.tags:
            del self.tags["version"]

        self._report_hostname = _get_config("DD_TRACE_REPORT_HOSTNAME", False, asbool)

        self._health_metrics_enabled = _get_config("DD_TRACE_HEALTH_METRICS_ENABLED", False, asbool)

        self._telemetry_enabled = _get_config("DD_INSTRUMENTATION_TELEMETRY_ENABLED", True, asbool)
        self._telemetry_heartbeat_interval = _get_config("DD_TELEMETRY_HEARTBEAT_INTERVAL", 60, float)
        self._telemetry_dependency_collection = _get_config("DD_TELEMETRY_DEPENDENCY_COLLECTION_ENABLED", True, asbool)

        # Validate OTEL_METRICS_EXPORTER at most once, so its warnings and telemetry are not duplicated.
        runtime_metrics_enabled = _get_config("DD_RUNTIME_METRICS_ENABLED", False, asbool)
        # DD_SDK_MODE=otel makes true the default of DD_METRICS_OTEL_ENABLED, DD_TRACE_OTEL_ENABLED and
        # DD_LOGS_OTEL_ENABLED. OTEL_SDK_DISABLED=true still disables them.
        otel_metrics_enabled = _get_config(
            "DD_METRICS_OTEL_ENABLED", self._sdk_mode == "otel", asbool, "OTEL_SDK_DISABLED"
        )
        otel_metrics_exporter_enabled = (
            runtime_metrics_enabled or otel_metrics_enabled
        ) and validate_and_report_otel_metrics_exporter_enabled()
        # An explicit OTEL_METRICS_EXPORTER=none also disables runtime metrics.
        self._runtime_metrics_enabled = runtime_metrics_enabled and otel_metrics_exporter_enabled
        self._runtime_metrics_runtime_id_enabled = _get_config(
            "DD_TRACE_EXPERIMENTAL_RUNTIME_ID_ENABLED", False, asbool
        )
        self._experimental_features_enabled = _get_config(
            "DD_TRACE_EXPERIMENTAL_FEATURES_ENABLED", set(), lambda x: set(x.strip().upper().split(","))
        )

        # Emit deprecation warning if env var is set (still functional, removal in 5.0.0)
        if "DD_TRACE_128_BIT_TRACEID_GENERATION_ENABLED" in env:
            deprecate(
                "DD_TRACE_128_BIT_TRACEID_GENERATION_ENABLED is deprecated",
                message="128-bit trace ID generation will become mandatory in version 5.0.0.",
                removal_version="5.0.0",
                category=DDTraceDeprecationWarning,
            )
        _native_config.set_128_bit_trace_id_enabled(
            _get_config("DD_TRACE_128_BIT_TRACEID_GENERATION_ENABLED", True, asbool)
        )

        self._128_bit_trace_id_logging_enabled = _get_config("DD_TRACE_128_BIT_TRACEID_LOGGING_ENABLED", False, asbool)
        self._sampling_rules = _get_config("DD_SPAN_SAMPLING_RULES")
        self._sampling_rules_file = _get_config("DD_SPAN_SAMPLING_RULES_FILE")

        # Propagation styles
        # DD_TRACE_PROPAGATION_STYLE_EXTRACT and DD_TRACE_PROPAGATION_STYLE_INJECT
        #  take precedence over DD_TRACE_PROPAGATION_STYLE
        # if DD_TRACE_PROPAGATION_BEHAVIOR_EXTRACT is set to ignore
        # we set DD_TRACE_PROPAGATION_STYLE_EXTRACT to [_PROPAGATION_STYLE_NONE] since no extraction will heeded
        self._propagation_behavior_extract = _get_config(
            ["DD_TRACE_PROPAGATION_BEHAVIOR_EXTRACT"], _PROPAGATION_BEHAVIOR_DEFAULT, self._lower
        )
        if self._propagation_behavior_extract != _PROPAGATION_BEHAVIOR_IGNORE:
            self._propagation_style_extract = _parse_propagation_styles(
                _get_config(
                    "DD_TRACE_PROPAGATION_STYLE_EXTRACT",
                    _PROPAGATION_STYLE_DEFAULT,
                    otel_env="OTEL_PROPAGATORS",
                )
            )
        else:
            log.debug(
                """DD_TRACE_PROPAGATION_BEHAVIOR_EXTRACT is set to ignore,
                setting DD_TRACE_PROPAGATION_STYLE_EXTRACT to empty list"""
            )
            self._propagation_style_extract = [_PROPAGATION_STYLE_NONE]
        self._propagation_style_inject = _parse_propagation_styles(
            _get_config(
                "DD_TRACE_PROPAGATION_STYLE_INJECT",
                _PROPAGATION_STYLE_DEFAULT,
                otel_env="OTEL_PROPAGATORS",
            )
        )

        self._propagation_extract_first = _get_config("DD_TRACE_PROPAGATION_EXTRACT_FIRST", False, asbool)

        self._propagation_as_span_links = _get_config(
            "DD_TRACE_PROPAGATION_AS_SPAN_LINKS",
            set(),
            # Expected format: comma-separated integration names (e.g. "kafka,google_cloud_pubsub").
            lambda x: {name.strip() for name in x.split(",") if name.strip()},
        )
        self._baggage_tag_keys = _get_config(
            "DD_TRACE_BAGGAGE_TAG_KEYS", ["user.id", "account.id", "session.id"], lambda x: x.strip().split(",")
        )

        # Datadog tracer tags propagation
        x_datadog_tags_max_length = _get_config("DD_TRACE_X_DATADOG_TAGS_MAX_LENGTH", 512, int)
        if x_datadog_tags_max_length < 0:
            log.warning(
                ("Invalid value %r provided for DD_TRACE_X_DATADOG_TAGS_MAX_LENGTH, only non-negative values allowed"),
                x_datadog_tags_max_length,
            )
            x_datadog_tags_max_length = 0
        self._x_datadog_tags_max_length = x_datadog_tags_max_length
        self._x_datadog_tags_enabled = x_datadog_tags_max_length > 0

        self._trace_compute_stats = _get_config("DD_TRACE_STATS_COMPUTATION_ENABLED", True, asbool)
        self._otel_stats_computation_enabled = _get_config("OTEL_TRACES_SPAN_METRICS_ENABLED", None, asbool)
        self._trace_stats_additional_tags = _get_config(
            "DD_TRACE_STATS_ADDITIONAL_TAGS",
            [],
            lambda value: [tag.strip() for tag in value.split(",") if tag.strip()],
        )
        # Cardinality limits for stats aggregation keys
        self._trace_stats_cardinality_limits: dict[str, int] = {}
        for env_name, field, limit_default in (
            ("DD_TRACE_STATS_CARDINALITY_LIMIT", "whole_key_limit", 7000),
            ("DD_TRACE_STATS_RESOURCE_CARDINALITY_LIMIT", "resource_limit", 1024),
            ("DD_TRACE_STATS_HTTP_ENDPOINT_CARDINALITY_LIMIT", "http_endpoint_limit", 512),
            ("DD_TRACE_STATS_PEER_TAGS_CARDINALITY_LIMIT", "peer_tags_limit", 512),
            ("DD_TRACE_STATS_ADDITIONAL_TAGS_CARDINALITY_LIMIT", "additional_tags_limit", 100),
        ):
            limit = _get_config(env_name, limit_default, int)
            if limit <= 0:
                log.warning("Invalid value %r provided for %s, only positive values allowed", limit, env_name)
                limit = limit_default
            self._trace_stats_cardinality_limits[field] = limit

        self._client_side_stats_obfuscation = _get_config(
            "_DD_TRACE_STATS_COMPUTATION_EXPERIMENTAL_CLIENT_OBFUSCATION_ENABLED", True, asbool
        )
        self._http_client_tag_query_string = _get_config("DD_TRACE_HTTP_CLIENT_TAG_QUERY_STRING", "true")

        dd_trace_obfuscation_query_string_regexp = _get_config(
            "DD_TRACE_OBFUSCATION_QUERY_STRING_REGEXP", DD_TRACE_OBFUSCATION_QUERY_STRING_REGEXP_DEFAULT
        )
        self._query_string_obfuscation_preserve_delimiter = (
            dd_trace_obfuscation_query_string_regexp == DD_TRACE_OBFUSCATION_QUERY_STRING_REGEXP_DEFAULT
        )
        self._global_query_string_obfuscation_disabled = dd_trace_obfuscation_query_string_regexp == ""
        self._obfuscation_query_string_pattern = None
        self._http_tag_query_string = True  # Default behaviour of query string tagging in http.url
        try:
            self._obfuscation_query_string_pattern = re.compile(
                dd_trace_obfuscation_query_string_regexp.encode("ascii")
            )
        except Exception:
            log.warning("Invalid obfuscation pattern, disabling query string tracing", exc_info=True)
            self._http_tag_query_string = False  # Disable query string tagging if malformed obfuscation pattern

        self._ci_visibility_agentless_enabled = agentless.ci_visibility
        self._ci_visibility_agentless_url = _get_config("DD_CIVISIBILITY_AGENTLESS_URL", "")
        self._ci_visibility_intelligent_testrunner_enabled = _get_config("DD_CIVISIBILITY_ITR_ENABLED", True, asbool)
        self._ci_visibility_log_level = _get_config("DD_CIVISIBILITY_LOG_LEVEL", "info")
        self._test_session_name = _get_config("DD_TEST_SESSION_NAME")
        self._test_visibility_early_flake_detection_enabled = _get_config(
            "DD_CIVISIBILITY_EARLY_FLAKE_DETECTION_ENABLED", True, asbool
        )
        self._otel_trace_enabled = _get_config(
            "DD_TRACE_OTEL_ENABLED", self._sdk_mode == "otel", asbool, "OTEL_SDK_DISABLED"
        )
        # Report the trace exporter under its own name, as DD_SDK_MODE=otel makes otlp its default. The agent
        # configuration only selects it from the environment, so it is reported from there too, and not from the
        # stable configuration files.
        traces_exporter = env.get("OTEL_TRACES_EXPORTER", "")
        if is_unset_exporter_list(traces_exporter):
            telemetry_writer.add_configuration(
                "OTEL_TRACES_EXPORTER", "otlp" if self._sdk_mode == "otel" else None, "default"
            )
        else:
            telemetry_writer.add_configuration("OTEL_TRACES_EXPORTER", traces_exporter, "env_var")
        if self._otel_trace_semantics_enabled:
            _peer_service_defaults_enabled = _get_config(
                "DD_TRACE_PEER_SERVICE_DEFAULTS_ENABLED", False, asbool, report_telemetry=False
            )
            if _peer_service_defaults_enabled:
                log.warning(
                    "DD_TRACE_PEER_SERVICE_DEFAULTS_ENABLED is set to true, but "
                    "DD_TRACE_OTEL_SEMANTICS_ENABLED is enabled. Peer service defaults stay disabled."
                )
                telemetry_writer.add_count_metric(
                    TELEMETRY_NAMESPACE.TRACERS,
                    "otel.semantics.config_override",
                    1,
                    (("config_datadog", "dd_trace_peer_service_defaults_enabled"),),
                )
            _span_attribute_schema = _get_config("DD_TRACE_SPAN_ATTRIBUTE_SCHEMA", "v0", report_telemetry=False)
            if _span_attribute_schema != "v0":
                log.warning(
                    "DD_TRACE_SPAN_ATTRIBUTE_SCHEMA is set to a version other than v0, but "
                    "DD_TRACE_OTEL_SEMANTICS_ENABLED is enabled. Schema v0 is used instead."
                )
                telemetry_writer.add_count_metric(
                    TELEMETRY_NAMESPACE.TRACERS,
                    "otel.semantics.config_override",
                    1,
                    (("config_datadog", "dd_trace_span_attribute_schema"),),
                )
        self._otel_metrics_enabled = otel_metrics_enabled and otel_metrics_exporter_enabled
        self._otel_logs_enabled = _get_config(
            "DD_LOGS_OTEL_ENABLED",
            self._sdk_mode == "otel",
            asbool,
            ["OTEL_LOGS_EXPORTER", "OTEL_SDK_DISABLED"],
        )
        # Use the same parsing as the OTEL_SDK_DISABLED remapping, so a value is either applied to every
        # signal or rejected as invalid for every signal.
        otel_sdk_disabled_raw, otel_sdk_enabled = parse_otel_env("OTEL_SDK_DISABLED")
        if otel_sdk_enabled == "False":
            # OTEL_SDK_DISABLED=true turns off the OpenTelemetry metrics and logs providers even when
            # DD_METRICS_OTEL_ENABLED or DD_LOGS_OTEL_ENABLED is true. Otherwise ddtrace would still install
            # providers that export nothing, and disable log injection for them.
            overridden = []
            if self._otel_metrics_enabled:
                self._otel_metrics_enabled = False
                overridden.append("DD_METRICS_OTEL_ENABLED")
            if self._otel_logs_enabled:
                self._otel_logs_enabled = False
                overridden.append("DD_LOGS_OTEL_ENABLED")
            if overridden:
                _report_otel_sdk_disabled_overrides(overridden, otel_sdk_disabled_raw)
            # OTEL_SDK_DISABLED=true disables tracing too, so only an explicit DD_TRACE_ENABLED=true turns it back on
            if self._sdk_mode == "otel" and self._tracing_enabled:
                _warn_tracing_enabled_with_otel_sdk_disabled(
                    self._otel_trace_enabled, self._otel_trace_semantics_enabled
                )
        if self._otel_trace_enabled or self._otel_logs_enabled or self._otel_metrics_enabled:
            # Replaces the default otel api runtime context with DDRuntimeContext
            # https://github.com/open-telemetry/opentelemetry-python/blob/v1.16.0/opentelemetry-api/src/opentelemetry/context/__init__.py#L53
            env["OTEL_PYTHON_CONTEXT"] = "ddcontextvars_context"
        self._otel_enabled = self._otel_trace_enabled or self._otel_metrics_enabled or self._otel_logs_enabled

        self._trace_methods = _get_config("DD_TRACE_METHODS")

        self._llmobs_agentless_enabled = agentless.llmobs
        self._llmobs_instrumented_proxy_urls = _get_config(
            "DD_LLMOBS_INSTRUMENTED_PROXY_URLS", None, lambda x: set(x.strip().split(","))
        )

        self._model_lab_enabled: bool = _get_config("DD_MODEL_LAB_ENABLED", False, asbool)

        # Swap the model on eligible LLM calls per an Online Experiment on the ML app's model flag.
        self._llmobs_model_ab_enabled: bool = _get_config("DD_LLMOBS_MODEL_AB_ENABLED", True, asbool)

        self._llmobs_payload_size_limit = _get_config(
            "DD_LLMOBS_PAYLOAD_SIZE_BYTES", DEFAULT_EVP_PAYLOAD_SIZE_LIMIT, int
        )
        self._llmobs_event_size_limit = _get_config("DD_LLMOBS_EVENT_SIZE_BYTES", DEFAULT_EVP_EVENT_SIZE_LIMIT, int)
        if "DD_LLMOBS_ML_APP" in env:
            deprecate(
                "DD_LLMOBS_ML_APP is deprecated",
                message="Use DD_SERVICE instead to identify your agentic service.",
                removal_version="5.0.0",
                category=DDTraceDeprecationWarning,
            )
        self._inject_force = _get_config("DD_INJECT_FORCE", None, asbool)
        # Telemetry for whether ssi instrumented an app is tracked by the `instrumentation_source` config
        self._lib_was_injected = _get_config("_DD_PY_SSI_INJECT", False, asbool, report_telemetry=False)
        self._inject_enabled = _get_config("DD_INJECTION_ENABLED")
        if "DD_TRACE_INFERRED_SPANS_ENABLED" in env:
            deprecate(
                "DD_TRACE_INFERRED_SPANS_ENABLED is deprecated",
                message="Please use DD_TRACE_INFERRED_PROXY_SERVICES_ENABLED instead.",
                removal_version="5.0.0",
                category=DDTraceDeprecationWarning,
            )
        self._inferred_proxy_services_enabled = _get_config("DD_TRACE_INFERRED_PROXY_SERVICES_ENABLED", False, asbool)
        self._trace_safe_instrumentation_enabled = _get_config("DD_TRACE_SAFE_INSTRUMENTATION_ENABLED", False, asbool)
        self._otel_thread_context_enabled = _get_config("DD_TRACE_OTEL_CTX_ENABLED", True, asbool)

        # When True, the default span name for @tracer.wrap() on methods includes the class name.
        # Defaults to False to preserve backwards compatibility; will become True in 5.0.0.
        self._trace_wrap_span_name_include_class = _get_config(
            "DD_TRACE_WRAP_SPAN_NAME_INCLUDE_CLASS", default=False, modifier=asbool
        )

        # Resource renaming
        self._trace_resource_renaming_enabled = _get_config(
            "DD_TRACE_RESOURCE_RENAMING_ENABLED", default=False, modifier=asbool
        )
        self._trace_resource_renaming_always_simplified_endpoint = _get_config(
            "DD_TRACE_RESOURCE_RENAMING_ALWAYS_SIMPLIFIED_ENDPOINT", default=False, modifier=asbool
        )

        # Long-running span interval configurations
        # Only supported for Ray spans for now
        self._long_running_flush_interval = _get_config(
            "DD_TRACE_EXPERIMENTAL_LONG_RUNNING_FLUSH_INTERVAL", default=120.0, modifier=float
        )
        self._long_running_initial_flush_interval = _get_config(
            "DD_TRACE_EXPERIMENTAL_LONG_RUNNING_INITIAL_FLUSH_INTERVAL", default=10.0, modifier=float
        )
        # When True, traces are sent via the JSON span intake (agentless EvP), e.g. browser-intake-*.
        self._trace_agentless_enabled = agentless.apm_tracing
        if self._trace_agentless_enabled:
            log.debug(
                "APM Agentless enabled: health metrics are disabled. Hostnames will be resolved by "
                "ddtrace; spans will be sent directly to the Datadog intake, bypassing the agent. "
                "Client-side stats, when enabled, are sent to the stats intake rather than the agent.",
            )
            # DD_TRACE_STATS_COMPUTATION_ENABLED stays honoured: libdatadog sends the stats to the
            # stats intake instead of the agent's /v0.6/stats (see _resolve_agentless_stats_endpoint).
            self._report_hostname = True
            self._health_metrics_enabled = False

    @property
    def _raise(self) -> bool:
        return _native_config.get_raise()

    @_raise.setter
    def _raise(self, value: bool) -> None:
        _native_config.set_raise(bool(value))

    @property
    def _128_bit_trace_id_enabled(self) -> bool:
        return _native_config.get_128_bit_trace_id_enabled()

    @_128_bit_trace_id_enabled.setter
    def _128_bit_trace_id_enabled(self, value: bool) -> None:
        _native_config.set_128_bit_trace_id_enabled(bool(value))

    def __getattr__(self, name: str) -> Any:
        if name in self._config:
            return self._config[name].value()
        elif name in self._integration_configs:
            return self._integration_configs[name]
        elif name in INTEGRATION_CONFIGS:
            # Allows for accessing integration configs before an integration is patched
            self._integration_configs[name] = IntegrationConfig(self, name)
            return self._integration_configs[name]
        raise AttributeError(f"{type(self)} object has no attribute {name}, {name} is not a valid configuration")

    def __reduce__(self) -> tuple[Any, tuple[Any, ...]]:
        # (AIPTS-1715): The config object is a process-global singleton.
        # If pickled by value, the config would drag its entire state
        # into the payload, recursing in __getattr__.
        # We have to pickle it by reference instead, so that the singleton can be re-resolved
        # in the destination process when being unpickled.
        return (_get_global_config, ())

    def _add_extra_service(self, service_name: str) -> None:
        if self._extra_services_queue is None:
            return

        if service_name == self.service or service_name in self._extra_services_sent:
            return

        if self._extra_services_queue.put(service_name):
            self._extra_services_sent.add(service_name)

    def _get_extra_services(self) -> set[str]:
        if self._extra_services_queue is None:
            return set()
        self._extra_services.update(set(self._extra_services_queue.snatchall()) - {""})
        while len(self._extra_services) > 64:
            self._extra_services.pop()
        return self._extra_services

    def _recompute_integration_default_services(self) -> None:
        names: set[str] = set()
        for int_conf in self._integration_configs.values():
            names.update(_integration_default_service_names_from_config(int_conf))
        self._integration_default_services = frozenset(names)

    def _add(self, integration: str, settings: dict[str, Any], merge: bool = True) -> None:
        """Internal API that registers an integration with given default
        settings.

        :param str integration: The integration name (i.e. `requests`)
        :param dict settings: A dictionary that contains integration settings;
            to preserve immutability of these values, the dictionary is copied
            since it contains integration defaults.
        :param bool merge: Whether to merge any existing settings with those provided,
            or if we should overwrite the settings with those provided;
            Note: when merging existing settings take precedence, and the existing HTTP settings
            (config.<integration>.http) are kept; overwriting resets them.
        """
        if integration not in INTEGRATION_CONFIGS:
            log.error(
                "%s not found in INTEGRATION_CONFIGS, the following settings will be ignored: %s", integration, settings
            )
            return

        # DEV: Use `getattr()` to call our `__getattr__` helper
        existing = getattr(self, integration)
        settings = deepcopy(settings)

        if merge:
            # DEV: This may appear backwards keeping `existing` as the "source" and `settings` as
            #   the "destination", but we do not want to let `_add(..., merge=True)` overwrite any
            #   existing settings
            #
            # >>> config.requests['split_by_domain'] = True
            # >>> config._add('requests', dict(split_by_domain=False))
            # >>> config.requests['split_by_domain']
            # True
            merged = IntegrationConfig(self, integration, _deepmerge(existing, settings))
            object.__setattr__(merged, "http", getattr(existing, "http", merged.http))
            self._integration_configs[integration] = merged
        else:
            self._integration_configs[integration] = IntegrationConfig(self, integration, settings)

        self._recompute_integration_default_services()

    @cachedmethod()
    def _header_tag_name(self, header_name: str) -> Optional[str]:
        tag_name: Optional[str] = self._http._header_tag_name(header_name)
        return tag_name

    def _get_service(self, default: Optional[str] = None) -> Optional[str]:
        """
        Returns the globally configured service or the default if none is configured.

        :param default: the default service to use if none is configured or
            found.
        :type default: str
        :rtype: str|None
        """

        # We check if self.service != _inferred_base_service since config.service
        # defaults to _inferred_base_service when no DD_SERVICE is set. In this case, we want to not
        # use the inferred base service value, and instead use the default if included. If we
        # didn't do this, we would have a massive breaking change from adding inferred_base_service,
        # which would be replacing any integration defaults since service is no longer None.
        # We also check if the service was user provided since an edge case may be that
        # DD_SERVICE == inferred base service, which would force the default to be returned
        # even though we want config.service in this case.
        if self.service and self.service == self._inferred_base_service and not self._is_user_provided_service:
            return default if default is not None else self.service

        # TODO: This method can be replaced with `config.service`.
        return self.service if self.service is not None else default

    def __repr__(self) -> str:
        cls = self.__class__
        integrations = ", ".join(self._integration_configs.keys())
        rc_configs = ", ".join(self._config.keys())
        return f"{cls.__module__}.{cls.__name__} integration_configs={integrations} rc_configs={rc_configs}"

    def __setattr__(self, key: str, value: Any) -> None:
        if key in ("_config", "_from_endpoint"):
            return super(self.__class__, self).__setattr__(key, value)
        elif key in self._config:
            self._config[key].set_value(value, "code")
            return None
        else:
            return super(self.__class__, self).__setattr__(key, value)

    def _reset(self) -> None:
        self._config = _default_config()

    def _lower(self, value: str) -> str:
        return value.lower()


def _get_global_config() -> Config:
    """Re-resolve the process-global config singleton when unpickling."""
    return config


config = Config()
# Raise certain errors only if in testing raise mode to prevent crashing in production with non-critical errors
config._raise = _get_config("DD_TESTING_RAISE", False, asbool)

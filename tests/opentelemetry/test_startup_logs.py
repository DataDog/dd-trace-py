import json
import os
import subprocess
import sys

import pytest


_MARKER = "- DATADOG TRACER CONFIGURATION - "

# Keys every startup configuration reports, whether or not the corresponding setting is configured.
_OTEL_KEYS = frozenset(
    (
        "DD_TRACE_OTEL_ENABLED",
        "DD_TRACE_OTEL_SEMANTICS_ENABLED",
        "OTEL_TRACES_EXPORTER",
        "OTEL_TRACES_SAMPLER",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
        "OTEL_EXPORTER_OTLP_TRACES_TIMEOUT",
        "DD_LOGS_OTEL_ENABLED",
        "OTEL_LOGS_EXPORTER",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL",
        "OTEL_EXPORTER_OTLP_LOGS_HEADERS",
        "OTEL_EXPORTER_OTLP_LOGS_COMPRESSION",
        "DD_METRICS_OTEL_ENABLED",
        "OTEL_METRICS_EXPORTER",
        "OTEL_METRIC_EXPORT_INTERVAL",
        "OTEL_METRIC_EXPORT_TIMEOUT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL",
        "OTEL_EXPORTER_OTLP_METRICS_HEADERS",
        "OTEL_EXPORTER_OTLP_METRICS_COMPRESSION",
        "OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_PROTOCOL",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "OTEL_LOG_LEVEL",
        "OTEL_SERVICE_NAME",
        "OTEL_RESOURCE_ATTRIBUTES",
        "OTEL_PROPAGATORS",
    )
)


def _startup_process(env_overrides, code="import ddtrace.auto"):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DD_", "OTEL_"))}
    env.update(
        {
            "DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false",
            "DD_REMOTE_CONFIGURATION_ENABLED": "false",
            # Nothing listens there, so the tracer neither reaches an Agent nor waits on DNS.
            "DD_TRACE_AGENT_URL": "http://127.0.0.1:1",
            # The configuration is an INFO record, which the default WARNING level filters out.
            "DD_TRACE_LOG_LEVEL": "INFO",
        }
    )
    env.update(env_overrides)
    env = {k: v for k, v in env.items() if v is not None}
    process = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert process.returncode == 0, process.stderr
    return process


def _startup_configurations(env_overrides):
    """Start a ddtrace process and return the configurations its startup logs report."""
    process = _startup_process(env_overrides)
    return [
        json.loads(line.split(_MARKER, 1)[1])
        for line in (process.stdout + process.stderr).splitlines()
        if _MARKER in line
    ]


def test_startup_logs_report_otel_configuration():
    """The startup log is JSON that reports the effective OpenTelemetry configuration."""
    (configuration,) = _startup_configurations(
        {
            "DD_TRACE_STARTUP_LOGS": "true",
            "DD_SERVICE": "otel-startup",
            "DD_TRACE_OTEL_ENABLED": "true",
            "DD_LOGS_OTEL_ENABLED": "true",
            "DD_METRICS_OTEL_ENABLED": "true",
            "OTEL_TRACES_EXPORTER": "otlp",
            "OTEL_TRACES_SAMPLER": "parentbased_always_on",
            "OTEL_PROPAGATORS": "tracecontext,baggage",
            # Not the agent host, which the logs and metrics endpoints would otherwise default to.
            "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:4318",
            "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://127.0.0.1:4318/v1/traces",
            "OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE": "delta",
            "OTEL_METRIC_EXPORT_INTERVAL": "5000",
            "OTEL_METRIC_EXPORT_TIMEOUT": "4000",
            "OTEL_EXPORTER_OTLP_TRACES_TIMEOUT": "3000",
            "OTEL_EXPORTER_OTLP_COMPRESSION": "gzip",
        }
    )

    assert _OTEL_KEYS <= configuration.keys(), _OTEL_KEYS - configuration.keys()
    assert configuration["DD_TRACE_OTEL_ENABLED"] is True
    assert configuration["DD_LOGS_OTEL_ENABLED"] is True
    assert configuration["DD_METRICS_OTEL_ENABLED"] is True
    assert configuration["OTEL_TRACES_EXPORTER"] == "otlp"
    assert configuration["OTEL_LOGS_EXPORTER"] == "otlp"
    assert configuration["OTEL_TRACES_SAMPLER"] == "parentbased_always_on"
    assert "OTEL_TRACES_SAMPLER_ARG" not in configuration
    assert configuration["OTEL_PROPAGATORS"] == "tracecontext,baggage"
    assert configuration["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://localhost:4318"
    assert configuration["OTEL_EXPORTER_OTLP_PROTOCOL"] == "http/protobuf"
    assert configuration["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] == "http://127.0.0.1:4318/v1/traces"
    assert configuration["OTEL_EXPORTER_OTLP_TRACES_PROTOCOL"] == "http/protobuf"
    # Without signal-specific endpoints, the logs and metrics exporters derive theirs from the global one.
    assert configuration["OTEL_EXPORTER_OTLP_LOGS_ENDPOINT"] == "http://localhost:4318/v1/logs"
    assert configuration["OTEL_EXPORTER_OTLP_LOGS_PROTOCOL"] == "http/protobuf"
    assert configuration["OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"] == "http://localhost:4318/v1/metrics"
    assert configuration["OTEL_EXPORTER_OTLP_METRICS_PROTOCOL"] == "http/protobuf"
    assert configuration["OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE"] == "delta"
    assert configuration["OTEL_METRIC_EXPORT_INTERVAL"] == 5000
    assert configuration["OTEL_METRIC_EXPORT_TIMEOUT"] == 4000
    assert configuration["OTEL_METRICS_EXPORTER"] == "otlp"
    assert configuration["OTEL_EXPORTER_OTLP_TRACES_TIMEOUT"] == 3000
    assert configuration["OTEL_EXPORTER_OTLP_LOGS_COMPRESSION"] == "gzip"
    assert configuration["OTEL_EXPORTER_OTLP_METRICS_COMPRESSION"] == "gzip"
    assert configuration["OTEL_SERVICE_NAME"] == "otel-startup"
    assert configuration["OTEL_RESOURCE_ATTRIBUTES"]["service.name"] == "otel-startup"
    assert configuration["OTEL_LOG_LEVEL"] == "info"


def test_startup_logs_report_otel_defaults():
    (configuration,) = _startup_configurations({"DD_TRACE_STARTUP_LOGS": "true"})

    assert _OTEL_KEYS <= configuration.keys(), _OTEL_KEYS - configuration.keys()
    assert configuration["DD_TRACE_OTEL_ENABLED"] is False
    assert configuration["DD_TRACE_OTEL_SEMANTICS_ENABLED"] is False
    assert configuration["DD_LOGS_OTEL_ENABLED"] is False
    assert configuration["DD_METRICS_OTEL_ENABLED"] is False
    assert configuration["OTEL_TRACES_EXPORTER"] == "none"
    assert configuration["OTEL_LOGS_EXPORTER"] == "none"
    assert configuration["OTEL_TRACES_SAMPLER"] == "datadog_agent_rates"
    assert configuration["OTEL_PROPAGATORS"] == "datadog,tracecontext,baggage"
    assert configuration["OTEL_EXPORTER_OTLP_PROTOCOL"] == "http/protobuf"
    assert configuration["OTEL_EXPORTER_OTLP_TRACES_PROTOCOL"] == "http/protobuf"
    assert configuration["OTEL_EXPORTER_OTLP_LOGS_PROTOCOL"] == "http/protobuf"
    assert configuration["OTEL_EXPORTER_OTLP_METRICS_PROTOCOL"] == "http/protobuf"
    assert configuration["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"].endswith(":4318/v1/traces")
    assert configuration["OTEL_EXPORTER_OTLP_TRACES_HEADERS"] == {}
    assert configuration["OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE"] == "delta"
    assert configuration["OTEL_METRIC_EXPORT_INTERVAL"] == 10000
    assert configuration["OTEL_METRIC_EXPORT_TIMEOUT"] == 7500
    assert configuration["OTEL_METRICS_EXPORTER"] == "none"
    assert configuration["OTEL_EXPORTER_OTLP_TRACES_TIMEOUT"] == 10000
    assert configuration["OTEL_EXPORTER_OTLP_LOGS_COMPRESSION"] == "none"
    assert configuration["OTEL_EXPORTER_OTLP_METRICS_COMPRESSION"] == "none"


def test_startup_logs_debug_mode_reports_otel_log_level():
    (configuration,) = _startup_configurations({"DD_TRACE_DEBUG": "true"})

    assert configuration["OTEL_LOG_LEVEL"] == "debug"


@pytest.mark.parametrize("debug", ["false", "true"])
def test_startup_logs_disabled(debug):
    assert _startup_configurations({"DD_TRACE_STARTUP_LOGS": "false", "DD_TRACE_DEBUG": debug}) == []


@pytest.mark.parametrize(
    "app_level,trace_level,handler_level,disabled,expected",
    [
        ("INFO", None, "NOTSET", False, True),
        ("WARNING", None, "NOTSET", False, False),
        ("INFO", "WARNING", "NOTSET", False, False),
        ("INFO", None, "WARNING", False, False),
        ("INFO", None, "NOTSET", True, False),
    ],
)
def test_startup_logs_use_application_logging(app_level, trace_level, handler_level, disabled, expected):
    process = _startup_process(
        {"DD_TRACE_LOG_LEVEL": trace_level},
        code=(
            "import logging, sys\n"
            f"logging.basicConfig(level=logging.{app_level}, stream=sys.stdout, format='%(levelname)s:%(message)s')\n"
            f"logging.getLogger().handlers[0].setLevel(logging.{handler_level})\n"
            + ("logging.disable(logging.INFO)\n" if disabled else "")
            + "import ddtrace.auto\n"
        ),
    )
    records = [line for line in process.stdout.splitlines() if _MARKER in line]
    assert len(records) == int(expected)
    if expected:
        assert records[0].startswith("INFO:")
    assert _MARKER not in process.stderr


def test_startup_logs_respect_default_log_level():
    """Startup logs are not written when the ddtrace logger level filters out INFO records."""
    assert _startup_configurations({"DD_TRACE_STARTUP_LOGS": "true", "DD_TRACE_LOG_LEVEL": None}) == []
    assert _startup_configurations({"DD_TRACE_STARTUP_LOGS": "true", "DD_TRACE_LOG_LEVEL": "WARNING"}) == []


def test_startup_logs_default_handler_uses_stdout():
    process = _startup_process({"DD_TRACE_LOG_LEVEL": "INFO"})
    records = [line for line in process.stdout.splitlines() if _MARKER in line]
    assert len(records) == 1
    assert records[0].startswith("INFO:")
    assert _MARKER not in process.stderr


def test_startup_logs_use_current_stdout_after_redirect_is_closed():
    process = _startup_process(
        {},
        code=(
            "import contextlib, io\n"
            "with io.StringIO() as stream:\n"
            "    with contextlib.redirect_stdout(stream):\n"
            "        import ddtrace\n"
            "import ddtrace.auto\n"
            "assert ddtrace.bootstrap.sitecustomize.loaded\n"
        ),
    )
    assert _MARKER in process.stdout
    assert _MARKER not in process.stderr


def test_startup_logs_do_not_wait_for_application_logging():
    process = _startup_process(
        {"DD_TRACE_LOG_LEVEL": None},
        code=(
            "import ddtrace.auto\n"
            "import logging, sys\n"
            "logging.basicConfig(level=logging.INFO, stream=sys.stdout)\n"
            "logging.info('application started')\n"
        ),
    )
    assert "application started" in process.stdout
    assert _MARKER not in process.stdout + process.stderr


def test_startup_logs_redact_otlp_credentials():
    (configuration,) = _startup_configurations(
        {
            "DD_TRACE_STARTUP_LOGS": "true",
            "OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Bearer secret-token",
            "OTEL_EXPORTER_OTLP_TRACES_HEADERS": "dd-api-key=secret-key, X-Custom = secret-value",
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://user:secret-password@127.0.0.1:4318/v1/traces?k=secret#s",
        }
    )

    assert "secret" not in json.dumps(configuration)
    assert configuration["OTEL_EXPORTER_OTLP_HEADERS"] == {"authorization": "<redacted>"}
    assert configuration["OTEL_EXPORTER_OTLP_TRACES_HEADERS"] == {
        "dd-api-key": "<redacted>",
        "x-custom": "<redacted>",
    }
    # The logs and metrics exporters fall back on the global headers.
    assert configuration["OTEL_EXPORTER_OTLP_LOGS_HEADERS"] == {"authorization": "<redacted>"}
    assert configuration["OTEL_EXPORTER_OTLP_METRICS_HEADERS"] == {"authorization": "<redacted>"}
    assert configuration["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] == "http://127.0.0.1:4318/v1/traces"


def test_startup_logs_redact_agent_credentials():
    (configuration,) = _startup_configurations(
        {
            "DD_TRACE_STARTUP_LOGS": "true",
            # Nothing listens there either, so the startup log also reports that the Agent is not reachable.
            "DD_TRACE_AGENT_URL": "http://user:secret-password@127.0.0.1:1",
            "DD_DOGSTATSD_URL": "udp://user:secret-password@127.0.0.1:8125",
        }
    )

    assert "secret" not in json.dumps(configuration)
    assert configuration["agent_url"] == "http://127.0.0.1:1"
    assert configuration["agent_error"] == "Agent not reachable at http://127.0.0.1:1"
    assert configuration["statsd_url"] == "udp://127.0.0.1:8125"


@pytest.mark.subprocess(
    env={"DD_TRACE_PROPAGATION_STYLE_INJECT": "datadog", "DD_TRACE_PROPAGATION_STYLE_EXTRACT": "tracecontext"},
)
def test_otel_propagators_unset_when_injection_and_extraction_differ():
    from ddtrace.internal import debug
    from ddtrace.internal.utils.tracer_debug_info import TracerDebugInfo
    from ddtrace.trace import tracer

    assert debug.collect(TracerDebugInfo.from_tracer(tracer))["OTEL_PROPAGATORS"] is None


@pytest.mark.subprocess(env={"OTEL_PROPAGATORS": "none"})
def test_otel_propagators_none():
    from ddtrace.internal import debug
    from ddtrace.internal.utils.tracer_debug_info import TracerDebugInfo
    from ddtrace.trace import tracer

    assert debug.collect(TracerDebugInfo.from_tracer(tracer))["OTEL_PROPAGATORS"] == "none"


@pytest.mark.subprocess(env={"OTEL_TRACES_EXPORTER": "otlp", "DD_TRACE_ENABLED": "false"})
def test_otel_traces_exporter_none_when_tracing_is_disabled():
    from ddtrace.internal import debug
    from ddtrace.internal.utils.tracer_debug_info import TracerDebugInfo
    from ddtrace.trace import tracer

    assert debug.collect(TracerDebugInfo.from_tracer(tracer))["OTEL_TRACES_EXPORTER"] == "none"


@pytest.mark.parametrize(
    "rules,expected",
    [
        ([], ("datadog_agent_rates", None)),
        ([{"sample_rate": 1.0}], ("parentbased_always_on", None)),
        ([{"sample_rate": 0.0}], ("parentbased_always_off", None)),
        ([{"sample_rate": 0.25}], ("parentbased_traceidratio", 0.25)),
        # The first rule matches every span, so the following rules never apply.
        ([{"sample_rate": 0.5}, {"sample_rate": 0.1, "service": "web"}], ("parentbased_traceidratio", 0.5)),
        ([{"sample_rate": 1.0, "service": "web"}], ("datadog_custom_rules", None)),
        ([{"sample_rate": 1.0, "name": "http.request"}], ("datadog_custom_rules", None)),
        ([{"sample_rate": 1.0, "resource": "GET /"}], ("datadog_custom_rules", None)),
        ([{"sample_rate": 1.0, "tags": {"k": "v"}}], ("datadog_custom_rules", None)),
    ],
)
def test_otel_traces_sampler(rules, expected):
    from ddtrace._trace.sampling_rule import SamplingRule
    from ddtrace.internal.debug import _otel_traces_sampler

    assert _otel_traces_sampler([SamplingRule(**rule) for rule in rules]) == expected


@pytest.mark.parametrize(
    "url,expected",
    [
        (None, None),
        ("", ""),
        ("unix:///var/run/datadog/apm.socket", "unix:///var/run/datadog/apm.socket"),
        ("http://collector:4318", "http://collector:4318"),
        ("https://collector:4318/v1/logs", "https://collector:4318/v1/logs"),
        ("http://user:password@collector:4318/v1/logs?token=t#f", "http://collector:4318/v1/logs"),
        ("http://[::1]:4317", "http://[::1]:4317"),
        ("collector:4317", "collector:4317"),
        ("user@collector:4317?token=t", "collector:4317"),
        ("http://user:sec/ret@collector:4318/v1/traces", None),
        ("http://user:sec?ret@collector:4318", None),
        ("http://user:sec#ret@collector:4318", None),
        ("http://user@pa/ss@collector:4318", None),
        ("user:sec?ret@collector:4317", None),
        ("http://user:p@ss@collector:4318/v1/traces", "http://collector:4318/v1/traces"),
        ("http://[::1", None),
    ],
)
def test_sanitize_url(url, expected):
    from ddtrace.internal.debug import _sanitize_url

    assert _sanitize_url(url) == expected


@pytest.mark.parametrize(
    "headers,expected",
    [
        (None, {}),
        ("", {}),
        ("key", {}),
        ("=value", {}),
        ("Key=value", {"key": "<redacted>"}),
        (" a = 1 ,b=2=3, c=", {"a": "<redacted>", "b": "<redacted>", "c": "<redacted>"}),
    ],
)
def test_redact_otlp_headers(headers, expected):
    from ddtrace.internal.debug import _redact_otlp_headers

    assert _redact_otlp_headers(headers) == expected


@pytest.mark.subprocess(
    env={
        "DD_SERVICE": "otel-startup",
        "DD_TAGS": "team:core",
        "OTEL_RESOURCE_ATTRIBUTES": "region=west, spaced = v ,encoded=a%2Cb,malformed,service.name=ignored",
    },
    # The SDK warns about the malformed attribute.
    err=None,
)
def test_otel_resource_attributes_report_the_sdk_resource():
    """The SDK adds OTEL_RESOURCE_ATTRIBUTES under the attributes ddtrace gives it, even when DD_TAGS is set."""
    from ddtrace.internal.settings._opentelemetry import otel_resource_attributes
    from ddtrace.internal.settings._opentelemetry import otel_sdk_resource_attributes

    reported = otel_sdk_resource_attributes()
    assert reported["team"] == "core"
    assert reported["region"] == "west"
    assert reported["spaced"] == "v"
    assert reported["encoded"] == "a,b"
    assert "malformed" not in reported
    assert reported["service.name"] == "otel-startup"

    try:
        from opentelemetry.sdk.resources import Resource
    except ImportError:
        # The SDK is optional: without it, only the parsing above is checked.
        Resource = None
    if Resource is not None:
        exported = Resource.create(otel_resource_attributes()).attributes
        # Neither the attributes the SDK describes itself with nor the random service.instance.id that recent SDK
        # versions generate for each process come from the configuration.
        exported = {
            k: v for k, v in exported.items() if not k.startswith("telemetry.sdk.") and k != "service.instance.id"
        }
        assert reported == exported, (reported, exported)

import os

import pytest


def _global_sampling_rule():
    from ddtrace.trace import tracer

    for rule in tracer._sampler.rules:
        if (
            rule.service is None
            and rule.name is None
            and rule.resource is None
            and not rule.tags
            and rule.provenance == "default"
        ):
            return rule
    assert False, "Rule not found"


@pytest.mark.subprocess(
    env={
        "OTEL_SERVICE_NAME": "Test",
        "DD_SERVICE": "DD_service_test",
        "OTEL_LOG_LEVEL": "debug",
        "DD_TRACE_DEBUG": "False",
        "OTEL_PROPAGATORS": "jaegar, tracecontext, b3",
        "DD_TRACE_PROPAGATION_STYLE": "b3",
        "OTEL_TRACES_SAMPLER": "always_off",
        "DD_TRACE_SAMPLING_RULES": '[{"sample_rate":0.1}]',
        "OTEL_TRACES_EXPORTER": "True",
        "DD_TRACE_ENABLED": "True",
        "OTEL_METRICS_EXPORTER": "none",
        "DD_RUNTIME_METRICS_ENABLED": "True",
        "OTEL_LOGS_EXPORTER": "warning",
        "OTEL_RESOURCE_ATTRIBUTES": "deployment.environment=prod,service.name=bleh,"
        "service.version=1.0,testtag1=random1,testtag2=random2,testtag3=random3,testtag4=random4",
        "DD_TAGS": "env:staging",
        "OTEL_SDK_DISABLED": "True",
        "DD_TRACE_OTEL_ENABLED": "True",
    },
    err=b"Trace sampler set from always_off to parentbased_always_off; only parent based sampling is supported.\n"
    b"Setting OTEL_TRACES_EXPORTER to True is not supported by ddtrace, this configuration will be ignored.\n"
    b"Following style not supported by ddtrace: jaegar.\n",
)
def test_dd_otel_mixed_env_configuration():
    from ddtrace import config
    from tests.opentelemetry.test_config import _global_sampling_rule

    assert config.service == "DD_service_test", config.service
    assert config._debug_mode is False, config._debug_mode
    assert config._propagation_style_extract == ["b3"], config._propagation_style_extract
    assert _global_sampling_rule().sample_rate == 0.1
    assert config._tracing_enabled is True, config._tracing_enabled
    assert config._runtime_metrics_enabled is False, config._runtime_metrics_enabled
    assert config._otel_trace_enabled is True, config._otel_trace_enabled
    assert config.tags == {
        "env": "staging",
    }, config.tags


@pytest.mark.subprocess(
    env={
        "OTEL_SERVICE_NAME": "Test",
        "OTEL_LOG_LEVEL": "debug",
        "OTEL_PROPAGATORS": "jaegar, tracecontext, b3",
        "OTEL_TRACES_SAMPLER": "always_off",
        "DD_TRACE_SAMPLING_RULES": '[{"sample_rate":0.9}]',
        "OTEL_TRACES_EXPORTER": "OTLP",
        "OTEL_METRICS_EXPORTER": "none",
        "OTEL_LOGS_EXPORTER": "warning",
        "OTEL_RESOURCE_ATTRIBUTES": "deployment.environment=prod,service.name=bleh,"
        "service.version=1.0,testtag1=random1,testtag2=random2,testtag3=random3,testtag4=random4",
        "OTEL_SDK_DISABLED": "False",
    },
    err=b"Trace sampler set from always_off to parentbased_always_off; only parent based sampling is supported.\n"
    b"Following style not supported by ddtrace: jaegar.\n"
    b"Setting OTEL_LOGS_EXPORTER to warning is not supported by ddtrace, this configuration will be ignored.\n",
)
def test_dd_otel_missing_dd_env_configuration():
    from ddtrace import config
    from tests.opentelemetry.test_config import _global_sampling_rule

    assert config.service == "Test", config.service
    assert config.version == "1.0"
    assert config._otel_trace_enabled is True, config._otel_trace_enabled
    assert config._debug_mode is True, config._debug_mode
    assert config._propagation_style_extract == ["tracecontext", "b3"], config._propagation_style_extract
    assert _global_sampling_rule().sample_rate == 0.9
    assert config._tracing_enabled is True, config._tracing_enabled
    assert config._runtime_metrics_enabled is False, config._runtime_metrics_enabled
    assert config.tags == {
        "env": "prod",
        "testtag1": "random1",
        "testtag2": "random2",
        "testtag3": "random3",
        "testtag4": "random4",
    }, config.tags


@pytest.mark.subprocess(env={"OTEL_SERVICE_NAME": "Test"})
def test_otel_service_configuration():
    from ddtrace import config

    assert config.service == "Test", config.service


@pytest.mark.subprocess(
    env={
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "",
    }
)
def test_empty_trace_protocol_falls_back_to_global_protocol():
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert otel_config.exporter.TRACES_PROTOCOL == "http/protobuf"


@pytest.mark.subprocess(
    env={
        "OTEL_SERVICE_NAME": "",
        "OTEL_RESOURCE_ATTRIBUTES": "service.name=resource-service",
        "OTEL_EXPORTER_OTLP_TIMEOUT": "",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "",
        "OTEL_METRIC_EXPORT_TIMEOUT": "",
        "OTEL_TRACES_SPAN_METRICS_ENABLED": "",
    }
)
def test_empty_otel_configuration_uses_defaults():
    from ddtrace import config
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert config.service == "resource-service"
    assert config._otel_stats_computation_enabled is None
    assert otel_config.exporter.TIMEOUT == 10000
    assert otel_config.exporter.PROTOCOL == "http/protobuf"
    assert otel_config.exporter.TRACES_PROTOCOL == "http/protobuf"
    assert otel_config.exporter.METRICS_METRIC_READER_EXPORT_TIMEOUT == 7500


@pytest.mark.subprocess(
    env={
        "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": None,
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": None,
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": None,
    },
    parametrize={"OTEL_EXPORTER_OTLP_PROTOCOL": [None, ""]},
)
def test_otlp_protocol_defaults_to_http_protobuf():
    from ddtrace.internal.settings._opentelemetry import otel_config

    exporter = otel_config.exporter
    assert exporter.PROTOCOL == "http/protobuf"
    assert exporter.ENDPOINT.endswith(":4318")
    for signal in ("TRACES", "METRICS", "LOGS"):
        assert getattr(exporter, signal + "_PROTOCOL") == "http/protobuf"
        assert getattr(exporter, signal + "_ENDPOINT").endswith(":4318/v1/" + signal.lower())


@pytest.mark.subprocess(
    env={
        "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "",
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc",
    }
)
def test_empty_signal_protocols_fall_back_to_global_protocol():
    from ddtrace.internal.settings._opentelemetry import otel_config

    for signal in ("TRACES", "METRICS", "LOGS"):
        assert getattr(otel_config.exporter, signal + "_PROTOCOL") == "grpc"
        assert getattr(otel_config.exporter, signal + "_ENDPOINT").endswith(":4317")


@pytest.mark.subprocess(
    env={
        "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": None,
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": None,
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": None,
    },
    parametrize={"OTEL_EXPORTER_OTLP_PROTOCOL": ["grpc", "http/protobuf"]},
)
def test_otlp_global_protocol_applies_to_all_signals():
    import os

    from ddtrace.internal.settings._opentelemetry import otel_config

    protocol = os.environ["OTEL_EXPORTER_OTLP_PROTOCOL"]
    for signal in ("TRACES", "METRICS", "LOGS"):
        assert getattr(otel_config.exporter, signal + "_PROTOCOL") == protocol
        suffix = ":4317" if protocol == "grpc" else ":4318/v1/" + signal.lower()
        assert getattr(otel_config.exporter, signal + "_ENDPOINT").endswith(suffix)


@pytest.mark.subprocess(
    env={
        "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "grpc",
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "grpc",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "grpc",
    },
    parametrize={"OTEL_EXPORTER_OTLP_PROTOCOL": [None, "http/protobuf"]},
)
def test_otlp_signal_protocols_override_global_protocol():
    from ddtrace.internal.settings._opentelemetry import otel_config

    for signal in ("TRACES", "METRICS", "LOGS"):
        assert getattr(otel_config.exporter, signal + "_PROTOCOL") == "grpc"
        assert getattr(otel_config.exporter, signal + "_ENDPOINT").endswith(":4317")


@pytest.mark.subprocess(env={"OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "unsupported"})
def test_unsupported_trace_protocol_uses_http_endpoint():
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert otel_config.exporter.TRACES_PROTOCOL == "http/protobuf"
    assert otel_config.exporter.TRACES_ENDPOINT.endswith(":4318/v1/traces")


@pytest.mark.subprocess(env={"OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": " HTTP/PROTOBUF "})
def test_whitespace_padded_trace_protocol_uses_http_endpoint():
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert otel_config.exporter.TRACES_PROTOCOL == "http/protobuf"
    assert otel_config.exporter.TRACES_ENDPOINT.endswith(":4318/v1/traces")


@pytest.mark.subprocess(
    env={
        "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4317",
    }
)
def test_global_grpc_trace_endpoint_is_used_without_http_path():
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert otel_config.exporter.TRACES_PROTOCOL == "grpc"
    assert otel_config.exporter.TRACES_ENDPOINT == "http://collector:4317"


@pytest.mark.subprocess(
    env={
        "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318",
    }
)
def test_trace_protocol_overrides_global_protocol_and_appends_http_path():
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert otel_config.exporter.TRACES_PROTOCOL == "http/protobuf"
    assert otel_config.exporter.TRACES_ENDPOINT == "http://collector:4318/v1/traces"


@pytest.mark.subprocess(
    env={
        "DD_AGENTLESS_ENABLED": "true",
        "_DD_APM_TRACING_AGENTLESS_ENABLED": "false",
        "DD_API_KEY": "foobarkey",
        "OTEL_TRACES_EXPORTER": "otlp",
    }
)
def test_apm_agentless_opt_out_keeps_local_otlp_trace_endpoint():
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert otel_config.exporter.TRACES_ENDPOINT.endswith(":4318/v1/traces")
    assert "otlp.datadoghq.com" not in otel_config.exporter.TRACES_ENDPOINT


@pytest.mark.subprocess(env={"OTEL_LOG_LEVEL": "debug"})
def test_otel_log_level_configuration_debug():
    from ddtrace import config

    assert config._debug_mode is True, config._debug_mode


@pytest.mark.subprocess(
    env={"OTEL_LOG_LEVEL": "trace"},
    err=b"Setting OTEL_LOG_LEVEL to trace is not supported by ddtrace, this configuration will be ignored.\n",
)
def test_otel_log_level_configuration_info():
    from ddtrace import config

    assert config._debug_mode is False, config._debug_mode


@pytest.mark.subprocess(
    env={"OTEL_LOG_LEVEL": "warning"},
    err=b"Setting OTEL_LOG_LEVEL to warning is not supported by ddtrace, this configuration will be ignored.\n",
)
def test_otel_log_level_configuration_unsupported():
    from ddtrace import config

    assert config._debug_mode is False, config._debug_mode


@pytest.mark.subprocess(env={"OTEL_PROPAGATORS": "b3, tracecontext"})
def test_otel_propagation_style_configuration():
    from ddtrace import config

    assert config._propagation_style_extract == ["b3", "tracecontext"], config._propagation_style_extract


@pytest.mark.subprocess(env={"OTEL_PROPAGATORS": "tracecontext, baggage, b3multi"}, err=b"")
def test_otel_baggage_propagation_style_configuration():
    from ddtrace import config

    expected_styles = ["tracecontext", "baggage", "b3multi"]
    assert config._propagation_style_extract == expected_styles
    assert config._propagation_style_inject == expected_styles


@pytest.mark.subprocess(
    env={"OTEL_PROPAGATORS": "jaegar, tracecontext, b3"}, err=b"Following style not supported by ddtrace: jaegar.\n"
)
def test_otel_propagation_style_configuration_unsupportedwarning():
    from ddtrace import config

    assert config._propagation_style_extract == ["tracecontext", "b3"], config._propagation_style_extract


@pytest.mark.subprocess(
    env={"OTEL_TRACES_SAMPLER": "always_on"},
    err=b"Trace sampler set from always_on to parentbased_always_on; only parent based sampling is supported.\n",
)
def test_otel_traces_sampler_configuration_alwayson():
    from tests.opentelemetry.test_config import _global_sampling_rule

    sample_rate = _global_sampling_rule().sample_rate
    assert sample_rate == 1.0, sample_rate


@pytest.mark.subprocess(
    env={"OTEL_TRACES_SAMPLER": "always_off"},
    err=b"Trace sampler set from always_off to parentbased_always_off; only parent based sampling is supported.\n",
)
def test_otel_traces_sampler_configuration_alwaysoff():
    from tests.opentelemetry.test_config import _global_sampling_rule

    sample_rate = _global_sampling_rule().sample_rate
    assert sample_rate == 0.0, sample_rate


@pytest.mark.subprocess(
    env={
        "OTEL_TRACES_SAMPLER": "traceidratio",
        "OTEL_TRACES_SAMPLER_ARG": "0.5",
    },
    err=b"Trace sampler set from traceidratio to parentbased_traceidratio; only parent based sampling is supported.\n",
)
def test_otel_traces_sampler_configuration_traceidratio():
    from tests.opentelemetry.test_config import _global_sampling_rule

    sample_rate = _global_sampling_rule().sample_rate
    assert sample_rate == 0.5, sample_rate


def test_otel_traces_sampler_configuration_from_stable_config(tmp_path, run_python_code_in_subprocess):
    """The OpenTelemetry sampler and its argument are read from the stable configuration files too."""
    import os

    local_config = tmp_path / "local.yaml"
    local_config.write_text("apm_configuration_default:\n  OTEL_TRACES_SAMPLER: parentbased_traceidratio\n")
    fleet_config = tmp_path / "fleet.yaml"
    fleet_config.write_text("apm_configuration_default:\n  OTEL_TRACES_SAMPLER_ARG: '0.25'\n")
    env = os.environ.copy()
    for name in ("DD_TRACE_SAMPLING_RULES", "DD_TRACE_SAMPLE_RATE", "OTEL_TRACES_SAMPLER", "OTEL_TRACES_SAMPLER_ARG"):
        env.pop(name, None)
    env["_DD_SC_LOCAL_FILE_OVERRIDE"] = str(local_config)
    env["_DD_SC_MANAGED_FILE_OVERRIDE"] = str(fleet_config)
    # The fleet stable configuration takes precedence over the environment
    env["OTEL_TRACES_SAMPLER_ARG"] = "0.5"

    stdout, stderr, status, _ = run_python_code_in_subprocess(
        code=(
            "from tests.opentelemetry.test_config import _global_sampling_rule\n"
            "print(_global_sampling_rule().sample_rate)\n"
        ),
        env=env,
    )
    assert status == 0, (stdout, stderr)
    assert stdout.decode().strip() == "0.25"


@pytest.mark.subprocess(env={"OTEL_TRACES_EXPORTER": "none"})
def test_otel_traces_exporter_configuration():
    from ddtrace import config

    assert config._tracing_enabled is False, config._tracing_enabled


@pytest.mark.subprocess(
    env={"OTEL_TRACES_EXPORTER": "true"},
    err=b"Setting OTEL_TRACES_EXPORTER to true is not supported by ddtrace, this configuration will be ignored.\n",
)
def test_otel_traces_exporter_configuration_unsupported_exporter():
    from ddtrace import config

    assert config._tracing_enabled is True, config._tracing_enabled


@pytest.mark.subprocess(
    env={"OTEL_TRACES_EXPORTER": "console,otlp"},
    err=b"OTEL_TRACES_EXPORTER: ignoring unsupported exporter console.\n",
)
def test_otel_traces_exporter_configuration_otlp_in_list():
    from ddtrace import config
    from ddtrace.internal.settings._agent import config as agent_config

    assert config._tracing_enabled is True, config._tracing_enabled
    assert agent_config.trace_otlp_export_enabled is True


@pytest.mark.subprocess(
    env={"OTEL_TRACES_EXPORTER": "zipkin,console"},
    err=b"Setting OTEL_TRACES_EXPORTER to zipkin,console is not supported by ddtrace, "
    b"this configuration will be ignored.\n",
)
def test_otel_traces_exporter_configuration_only_unsupported_in_list():
    from ddtrace import config
    from ddtrace.internal.settings._agent import config as agent_config

    assert config._tracing_enabled is True, config._tracing_enabled
    assert agent_config.trace_otlp_export_enabled is False


@pytest.mark.parametrize("exporters", ["", "  ", ", ,"])
def test_otel_traces_exporter_configuration_blank_is_unset(run_python_code_in_subprocess, exporters):
    env = os.environ.copy()
    env["OTEL_TRACES_EXPORTER"] = exporters
    out, err, status, _ = run_python_code_in_subprocess(
        """
from ddtrace import config

assert config._tracing_enabled is True, config._tracing_enabled
""",
        env=env,
    )
    assert status == 0, (out, err)
    assert b"OTEL_TRACES_EXPORTER" not in err, err


_EXPORTER_OUTCOMES_CODE = """
from ddtrace import config
from ddtrace.internal.settings._agent import config as agent_config

print(
    config._tracing_enabled,
    agent_config.trace_otlp_export_enabled,
    agent_config.trace_native_span_events,
    config._otel_metrics_enabled,
    config._runtime_metrics_enabled,
    config._otel_logs_enabled,
)
"""


@pytest.mark.parametrize("semantics_enabled", ["true", "false"])
@pytest.mark.parametrize("otel_env", ["OTEL_TRACES_EXPORTER", "OTEL_METRICS_EXPORTER", "OTEL_LOGS_EXPORTER"])
def test_otel_exporter_list_without_supported_entry_behaves_like_unset(
    run_python_code_in_subprocess, semantics_enabled, otel_env
):
    """A list holding only unsupported exporters falls back to the same settings as an unset value."""
    unset_env = os.environ.copy()
    for name in (
        "OTEL_TRACES_EXPORTER",
        "OTEL_METRICS_EXPORTER",
        "OTEL_LOGS_EXPORTER",
        "OTEL_SDK_DISABLED",
        "DD_TRACE_ENABLED",
        "DD_LOGS_OTEL_ENABLED",
        "DD_TRACE_AGENT_PROTOCOL_VERSION",
        "DD_TRACE_API_VERSION",
        "DD_TRACE_NATIVE_SPAN_EVENTS",
    ):
        unset_env.pop(name, None)
    unset_env.update(
        {
            "DD_TRACE_OTEL_SEMANTICS_ENABLED": semantics_enabled,
            "DD_METRICS_OTEL_ENABLED": "true",
            "DD_RUNTIME_METRICS_ENABLED": "true",
        }
    )

    def outcomes(env):
        out, err, status, _ = run_python_code_in_subprocess(_EXPORTER_OUTCOMES_CODE, env=env)
        assert status == 0, (out, err)
        return out

    assert outcomes({**unset_env, otel_env: "zipkin, Console ,"}) == outcomes(unset_env)


@pytest.mark.subprocess(env={"DD_METRICS_OTEL_ENABLED": "True", "OTEL_METRICS_EXPORTER": "none"})
def test_otel_metrics_exporter_configuration_none():
    from ddtrace import config

    assert config._runtime_metrics_enabled is False, config._runtime_metrics_enabled


@pytest.mark.subprocess(env={"DD_METRICS_OTEL_ENABLED": "True", "OTEL_METRICS_EXPORTER": "otlp"})
def test_otel_metrics_exporter_configuration_otlp():
    from ddtrace import config

    assert config._runtime_metrics_enabled is False, config._runtime_metrics_enabled


@pytest.mark.subprocess(
    env={"DD_METRICS_OTEL_ENABLED": "True", "OTEL_METRICS_EXPORTER": "true"},
    err=b"Setting OTEL_METRICS_EXPORTER to true is not supported by ddtrace, this configuration will be ignored.\n",
)
def test_otel_metrics_exporter_configuration_unsupported_exporter():
    from ddtrace import config

    assert config._runtime_metrics_enabled is False, config._runtime_metrics_enabled


@pytest.mark.subprocess(
    env={
        "DD_METRICS_OTEL_ENABLED": "True",
        "DD_RUNTIME_METRICS_ENABLED": "True",
        "OTEL_METRICS_EXPORTER": "console,otlp",
    },
    err=b"OTEL_METRICS_EXPORTER: ignoring unsupported exporter console.\n",
)
def test_otel_metrics_exporter_configuration_otlp_in_list():
    from ddtrace import config

    assert config._otel_metrics_enabled is True, config._otel_metrics_enabled
    assert config._runtime_metrics_enabled is True, config._runtime_metrics_enabled


@pytest.mark.parametrize("exporters", ["", "  ", ", ,"])
def test_otel_metrics_exporter_configuration_blank_is_unset(run_python_code_in_subprocess, exporters):
    env = os.environ.copy()
    env.update({"DD_METRICS_OTEL_ENABLED": "True", "OTEL_METRICS_EXPORTER": exporters})
    out, err, status, _ = run_python_code_in_subprocess(
        """
from ddtrace import config

assert config._otel_metrics_enabled is True, config._otel_metrics_enabled
""",
        env=env,
    )
    assert status == 0, (out, err)
    assert b"OTEL_METRICS_EXPORTER" not in err, err


@pytest.mark.subprocess(
    env={
        "DD_METRICS_OTEL_ENABLED": None,
        "DD_RUNTIME_METRICS_ENABLED": None,
        "OTEL_METRICS_EXPORTER": "prometheus,console",
    },
    err=b"",
)
def test_otel_metrics_exporter_not_validated_when_metrics_disabled():
    from ddtrace import config

    assert config._otel_metrics_enabled is False, config._otel_metrics_enabled
    assert config._runtime_metrics_enabled is False, config._runtime_metrics_enabled


@pytest.mark.subprocess(
    env={"DD_METRICS_OTEL_ENABLED": "True", "OTEL_METRICS_EXPORTER": "prometheus,console"},
    err=b"Setting OTEL_METRICS_EXPORTER to prometheus,console is not supported by ddtrace, "
    b"this configuration will be ignored.\n",
)
def test_otel_metrics_exporter_configuration_only_unsupported_in_list():
    from ddtrace import config

    # The value is ignored, so metrics keep the otlp default.
    assert config._otel_metrics_enabled is True, config._otel_metrics_enabled


@pytest.mark.subprocess(
    env={"OTEL_LOGS_EXPORTER": "console"},
    err=b"Setting OTEL_LOGS_EXPORTER to console is not supported by ddtrace, this configuration will be ignored.\n",
)
def test_otel_logs_exporter_configuration_unsupported():
    from ddtrace import config  # noqa: F401


@pytest.mark.subprocess(env={"OTEL_LOGS_EXPORTER": "none"}, err=b"")
def test_otel_logs_exporter_configuration():
    """
    Testing that a warning is not logged when 'none' value is found.
    """
    from ddtrace import config

    assert config._otel_logs_enabled is False


@pytest.mark.subprocess(env={"OTEL_LOGS_EXPORTER": "otlp"}, err=b"")
def test_otel_logs_exporter_configuration_otlp():
    from ddtrace import config

    assert config._otel_logs_enabled is True


@pytest.mark.subprocess(
    env={"OTEL_LOGS_EXPORTER": "otlp,console"},
    err=b"OTEL_LOGS_EXPORTER: ignoring unsupported exporter console.\n",
)
def test_otel_logs_exporter_configuration_otlp_in_list():
    from ddtrace import config

    assert config._otel_logs_enabled is True, config._otel_logs_enabled


@pytest.mark.parametrize("exporters", ["", "  ", ", ,"])
def test_otel_logs_exporter_configuration_blank_is_unset(run_python_code_in_subprocess, exporters):
    env = os.environ.copy()
    env.pop("DD_LOGS_OTEL_ENABLED", None)
    env["OTEL_LOGS_EXPORTER"] = exporters
    out, err, status, _ = run_python_code_in_subprocess(
        """
from ddtrace import config

assert config._otel_logs_enabled is False, config._otel_logs_enabled
""",
        env=env,
    )
    assert status == 0, (out, err)
    assert b"OTEL_LOGS_EXPORTER" not in err, err


@pytest.mark.subprocess(env={"OTEL_LOGS_EXPORTER": "otlp", "DD_LOGS_OTEL_ENABLED": "false"}, err=b"")
def test_dd_logs_otel_enabled_takes_precedence_over_otel_logs_exporter():
    from ddtrace import config

    assert config._otel_logs_enabled is False


@pytest.mark.subprocess(env={"OTEL_LOGS_EXPORTER": "otlp", "OTEL_SDK_DISABLED": "true"}, err=b"")
def test_otel_sdk_disabled_takes_precedence_over_otel_logs_exporter():
    from ddtrace import config

    assert config._otel_logs_enabled is False


@pytest.mark.subprocess(
    env={"DD_LOGS_OTEL_ENABLED": "true", "OTEL_SDK_DISABLED": "true"},
    err=b"DD_LOGS_OTEL_ENABLED enabled, but OTEL_SDK_DISABLED is true. These features stay disabled.\n",
)
def test_otel_sdk_disabled_takes_precedence_over_dd_logs_otel_enabled():
    from ddtrace import config

    assert config._otel_logs_enabled is False, config._otel_logs_enabled


@pytest.mark.subprocess(
    env={"DD_METRICS_OTEL_ENABLED": "true", "OTEL_SDK_DISABLED": "true"},
    err=b"DD_METRICS_OTEL_ENABLED enabled, but OTEL_SDK_DISABLED is true. These features stay disabled.\n",
)
def test_otel_sdk_disabled_takes_precedence_over_dd_metrics_otel_enabled():
    from ddtrace import config

    assert config._otel_metrics_enabled is False, config._otel_metrics_enabled


@pytest.mark.subprocess(
    env={"DD_LOGS_OTEL_ENABLED": "true", "DD_METRICS_OTEL_ENABLED": "true", "OTEL_SDK_DISABLED": "true"},
    err=b"DD_METRICS_OTEL_ENABLED and DD_LOGS_OTEL_ENABLED enabled, but OTEL_SDK_DISABLED is true. "
    b"These features stay disabled.\n",
)
def test_otel_sdk_disabled_takes_precedence_over_dd_metrics_and_logs_otel_enabled():
    from ddtrace import config

    assert config._otel_metrics_enabled is False, config._otel_metrics_enabled
    assert config._otel_logs_enabled is False, config._otel_logs_enabled


@pytest.mark.subprocess(
    env={
        "OTEL_SDK_DISABLED": " true ",
        "DD_TRACE_ENABLED": None,
        "DD_METRICS_OTEL_ENABLED": "true",
        "DD_LOGS_OTEL_ENABLED": "true",
    },
    err=b"Setting OTEL_SDK_DISABLED to  true  is not supported by ddtrace, this configuration will be ignored.\n",
)
def test_invalid_otel_sdk_disabled_is_ignored_for_every_signal():
    from ddtrace import config

    # A padded value is not a valid OTEL_SDK_DISABLED value: it neither disables tracing nor overrides
    # the Datadog metrics and logs settings.
    assert config._tracing_enabled is True, config._tracing_enabled
    assert config._otel_metrics_enabled is True, config._otel_metrics_enabled
    assert config._otel_logs_enabled is True, config._otel_logs_enabled


@pytest.mark.subprocess(
    env={"DD_LOGS_OTEL_ENABLED": "false", "DD_METRICS_OTEL_ENABLED": "false", "OTEL_SDK_DISABLED": "true"},
    err=b"",
)
def test_otel_sdk_disabled_with_dd_otel_signals_disabled_does_not_warn():
    from ddtrace import config

    assert config._otel_logs_enabled is False, config._otel_logs_enabled
    assert config._otel_metrics_enabled is False, config._otel_metrics_enabled


@pytest.mark.subprocess(
    env={"OTEL_RESOURCE_ATTRIBUTES": "deployment.environment.name=prod,service.name=bleh,service.version=1.0"}
)
def test_otel_resource_attributes_unified_tags():
    from ddtrace import config

    assert config.service == "bleh"
    assert config.version == "1.0"
    assert config.env == "prod"
    assert config.tags == {"env": "prod"}


@pytest.mark.subprocess(
    env={"OTEL_RESOURCE_ATTRIBUTES": "deployment.environment=legacy,deployment.environment.name=stable"}
)
def test_otel_resource_attributes_prefer_stable_environment():
    from ddtrace import config

    assert config.env == "stable"
    assert config.tags == {"env": "stable"}


@pytest.mark.subprocess(
    env={"OTEL_RESOURCE_ATTRIBUTES": "deployment.environment:prod,service.name:bleh,service.version:1.0"},
    err=b"Setting OTEL_RESOURCE_ATTRIBUTES to deployment.environment:prod,service.name:bleh,service.version:1.0"
    b" is not supported by ddtrace, this configuration will be ignored.\n",
)
def test_otel_resource_attributes_misconfigured_tags():
    from ddtrace import config  # noqa: F401


@pytest.mark.subprocess(
    env={
        "OTEL_RESOURCE_ATTRIBUTES": "deployment.environment=prod,service.name=bleh,"
        "service.version=1.0,testtag1=random1,testtag2=random2,testtag3=random3,testtag4=random4"
    }
)
def test_otel_resource_attributes_mixed_tags():
    from ddtrace import config

    assert config.service == "bleh"
    assert config.version == "1.0"
    assert config.env == "prod"
    assert config.tags == {
        "env": "prod",
        "testtag1": "random1",
        "testtag2": "random2",
        "testtag3": "random3",
        "testtag4": "random4",
    }, config.tags


@pytest.mark.subprocess(
    env={
        "OTEL_RESOURCE_ATTRIBUTES": "deployment.environment=prod,service.name=bleh,"
        "service.version=1.0,testtag1=random1,testtag2=random2,testtag3=random3,testtag4=random4,testtag5=random5,"
        "testtag6=random6,testtag7=random7,testtag8=random8"
    },
    err=b"To reduce cardinality, only the first 10 tags derived from OpenTelemetry resource attributes were kept: "
    b"['version:1.0', 'service:bleh', 'env:prod', 'testtag1:random1', 'testtag2:random2', 'testtag3:random3', "
    b"'testtag4:random4', 'testtag5:random5', 'testtag6:random6', 'testtag7:random7']. "
    b"Reduce the number of resource attributes to avoid dropping tags. Dropped tags: ['testtag8:random8']\n",
)
def test_otel_resource_attributes_tags_warning():
    from ddtrace import config

    assert config.env == "prod"
    assert config.service == "bleh", config.service
    assert config.version == "1.0"
    assert config.tags == {
        "env": "prod",
        "testtag1": "random1",
        "testtag2": "random2",
        "testtag3": "random3",
        "testtag4": "random4",
        "testtag5": "random5",
        "testtag6": "random6",
        "testtag7": "random7",
    }, config.tags


@pytest.mark.subprocess(
    env={
        "OTEL_SDK_DISABLED": "false",
        "DD_TRACE_OTEL_ENABLED": None,
        "DD_METRICS_OTEL_ENABLED": None,
        "DD_LOGS_OTEL_ENABLED": None,
    },
    err=b"",
)
def test_otel_sdk_disabled_false_does_not_enable_otel():
    from ddtrace import config

    assert config._otel_trace_enabled is False, config._otel_trace_enabled
    assert config._otel_metrics_enabled is False, config._otel_metrics_enabled
    assert config._otel_logs_enabled is False, config._otel_logs_enabled


@pytest.mark.subprocess(
    env={
        "OTEL_SDK_DISABLED": "",
        "DD_TRACE_OTEL_ENABLED": None,
        "DD_METRICS_OTEL_ENABLED": None,
        "DD_LOGS_OTEL_ENABLED": None,
    },
    err=b"",
)
def test_otel_sdk_disabled_empty_is_treated_as_unset():
    from ddtrace import config

    assert config._otel_trace_enabled is False, config._otel_trace_enabled
    assert config._otel_metrics_enabled is False, config._otel_metrics_enabled
    assert config._otel_logs_enabled is False, config._otel_logs_enabled


@pytest.mark.subprocess(env={"OTEL_LOGS_EXPORTER": "otlp", "OTEL_SDK_DISABLED": "false"}, err=b"")
def test_otel_sdk_disabled_false_keeps_otel_logs_exporter():
    from ddtrace import config

    assert config._otel_logs_enabled is True, config._otel_logs_enabled


@pytest.mark.subprocess(env={"OTEL_LOGS_EXPORTER": "none", "OTEL_SDK_DISABLED": "false"}, err=b"")
def test_otel_sdk_disabled_false_does_not_override_otel_logs_exporter():
    from ddtrace import config

    assert config._otel_logs_enabled is False, config._otel_logs_enabled


@pytest.mark.subprocess(env={"OTEL_SDK_DISABLED": "false", "DD_TRACE_OTEL_ENABLED": "true"}, err=b"")
def test_dd_trace_otel_enabled_with_otel_sdk_disabled_false():
    from ddtrace import config

    assert config._otel_trace_enabled is True, config._otel_trace_enabled


@pytest.mark.subprocess(env={"OTEL_SDK_DISABLED": "true", "DD_TRACE_OTEL_ENABLED": None})
def test_otel_sdk_disabled_configuration_true():
    from ddtrace import config

    assert config._otel_trace_enabled is False, config._otel_trace_enabled


@pytest.mark.subprocess(env={"OTEL_SDK_DISABLED": "true", "DD_TRACE_ENABLED": None}, err=b"")
def test_otel_sdk_disabled_true_disables_tracing():
    from ddtrace import config
    from ddtrace.trace import tracer

    assert config._tracing_enabled is False, config._tracing_enabled
    assert tracer.enabled is False


@pytest.mark.subprocess(env={"OTEL_SDK_DISABLED": "TRUE", "DD_TRACE_ENABLED": None}, err=b"")
def test_otel_sdk_disabled_is_case_insensitive():
    from ddtrace import config

    assert config._tracing_enabled is False, config._tracing_enabled


@pytest.mark.subprocess(env={"OTEL_SDK_DISABLED": "true", "DD_TRACE_ENABLED": "true"}, err=b"")
def test_dd_trace_enabled_takes_precedence_over_otel_sdk_disabled():
    from ddtrace import config

    assert config._tracing_enabled is True, config._tracing_enabled


@pytest.mark.subprocess(
    env={"OTEL_SDK_DISABLED": "true", "OTEL_TRACES_EXPORTER": "otlp", "DD_TRACE_ENABLED": None}, err=b""
)
def test_otel_sdk_disabled_takes_precedence_over_otel_traces_exporter():
    from ddtrace import config

    assert config._tracing_enabled is False, config._tracing_enabled


@pytest.mark.subprocess(env={"OTEL_SDK_DISABLED": "false", "DD_TRACE_ENABLED": None}, err=b"")
def test_otel_sdk_disabled_false_keeps_tracing_enabled():
    from ddtrace import config

    assert config._tracing_enabled is True, config._tracing_enabled


@pytest.mark.subprocess(
    env={"OTEL_SDK_DISABLED": "false", "OTEL_TRACES_EXPORTER": "none", "DD_TRACE_ENABLED": None}, err=b""
)
def test_otel_sdk_disabled_false_does_not_override_otel_traces_exporter():
    from ddtrace import config

    assert config._tracing_enabled is False, config._tracing_enabled


@pytest.mark.subprocess(env={"OTEL_SDK_DISABLED": "", "DD_TRACE_ENABLED": None})
def test_otel_sdk_disabled_empty_keeps_tracing_enabled():
    from ddtrace import config

    assert config._tracing_enabled is True, config._tracing_enabled


@pytest.mark.subprocess(
    env={"OTEL_RESOURCE_ATTRIBUTES": "service.version=1.0"},
)
def test_otel_resource_attributes_version_tag():
    from ddtrace import config

    assert config.version == "1.0"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("", []),
        ("key=value", [("key", "value")]),
        ("k1=v1,k2=v2,k3=v3", [("k1", "v1"), ("k2", "v2"), ("k3", "v3")]),
        ("  k1 = v1 ,  k2 = v2 ", [("k1", "v1"), ("k2", "v2")]),
        ("X-Test-Header=value", [("x-test-header", "value")]),
        ("invalid,key=value", [("key", "value")]),
        ("=value", []),
        ("key=val=extra", [("key", "val=extra")]),
        ("missing-equals", []),
        ("=value", []),
        ("  = value ,key=value", [("key", "value")]),
        ("key=", [("key", "")]),
    ],
)
def test_parse_otlp_headers(raw, expected):
    from ddtrace.internal.writer.writer import _parse_otlp_headers

    assert _parse_otlp_headers(raw) == expected


@pytest.mark.subprocess(env={"OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "grpc"})
def test_trace_metrics_endpoint_defaults_to_http_json():
    """The native trace-metrics exporter is HTTP/JSON only, so its endpoint must resolve to an
    HTTP /v1/metrics endpoint even when the metrics protocol is explicitly set to gRPC. Otherwise the
    auto-enable path would post JSON metrics to the gRPC endpoint (``:4317`` with no path).
    """
    from ddtrace.internal.settings._opentelemetry import otel_config

    endpoint = otel_config.exporter.TRACE_METRICS_ENDPOINT
    assert endpoint.startswith("http://")
    assert endpoint.endswith(":4318/v1/metrics"), endpoint


@pytest.mark.subprocess(env={"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318"})
def test_trace_metrics_endpoint_appends_path_to_global_endpoint():
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert otel_config.exporter.TRACE_METRICS_ENDPOINT == "http://collector:4318/v1/metrics"


@pytest.mark.subprocess(env={"OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "http://collector:9999/custom/path"})
def test_trace_metrics_endpoint_uses_signal_specific_endpoint_as_is():
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert otel_config.exporter.TRACE_METRICS_ENDPOINT == "http://collector:9999/custom/path"


@pytest.mark.subprocess(env={"DD_AGENTLESS_ENABLED": "true", "DD_API_KEY": "foobarkey"})
def test_otlp_metrics_and_logs_target_the_intake_when_agentless():
    """Agentless has no Agent OTLP receiver to export to, so the intake takes its place."""
    from ddtrace.internal.settings._opentelemetry import otel_config

    exporter = otel_config.exporter
    assert exporter.METRICS_ENDPOINT == "https://otlp.datadoghq.com/v1/metrics"
    assert exporter.LOGS_ENDPOINT == "https://otlp.datadoghq.com/v1/logs"
    assert exporter.METRICS_PROTOCOL == "http/protobuf"
    assert exporter.LOGS_PROTOCOL == "http/protobuf"


@pytest.mark.subprocess(env={"DD_AGENTLESS_ENABLED": "true", "DD_API_KEY": "foobarkey", "DD_SITE": "datadoghq.eu"})
def test_otlp_intake_follows_dd_site():
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert otel_config.exporter.METRICS_ENDPOINT == "https://otlp.datadoghq.eu/v1/metrics"


@pytest.mark.subprocess(env={"DD_API_KEY": "foobarkey"})
def test_otlp_metrics_and_logs_target_the_agent_without_agentless():
    """An API key alone must not divert OTLP export away from the Agent."""
    from ddtrace.internal.settings._opentelemetry import otel_config

    exporter = otel_config.exporter
    assert "otlp.datadoghq.com" not in exporter.METRICS_ENDPOINT
    assert "otlp.datadoghq.com" not in exporter.LOGS_ENDPOINT
    assert exporter.METRICS_PROTOCOL == "http/protobuf"
    assert exporter.LOGS_PROTOCOL == "http/protobuf"
    assert exporter.METRICS_ENDPOINT.endswith(":4318/v1/metrics")
    assert exporter.LOGS_ENDPOINT.endswith(":4318/v1/logs")


@pytest.mark.subprocess(
    env={"OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318/", "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf"}
)
def test_otlp_metrics_and_logs_http_endpoints_derive_from_global_endpoint():
    """The OpenTelemetry SDK HTTP exporters append the signal path to the global endpoint."""
    from ddtrace.internal.settings._opentelemetry import otel_config

    exporter = otel_config.exporter
    assert exporter.METRICS_ENDPOINT == "http://collector:4318/v1/metrics"
    assert exporter.LOGS_ENDPOINT == "http://collector:4318/v1/logs"


@pytest.mark.subprocess(
    env={
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4317",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc",
        "DD_AGENTLESS_ENABLED": "true",
        "DD_API_KEY": "foobarkey",
    }
)
def test_otlp_metrics_and_logs_grpc_endpoints_are_the_global_endpoint():
    """The OpenTelemetry SDK gRPC exporters use the global endpoint as-is, even in agentless mode."""
    from ddtrace.internal.settings._opentelemetry import otel_config

    exporter = otel_config.exporter
    assert exporter.METRICS_ENDPOINT == "http://collector:4317"
    assert exporter.LOGS_ENDPOINT == "http://collector:4317"


@pytest.mark.subprocess(
    env={
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "http://metrics:4318/custom",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "http://logs:4318/custom",
    }
)
def test_otlp_metrics_and_logs_signal_endpoints_take_precedence_over_global_endpoint():
    from ddtrace.internal.settings._opentelemetry import otel_config

    exporter = otel_config.exporter
    assert exporter.METRICS_ENDPOINT == "http://metrics:4318/custom"
    assert exporter.LOGS_ENDPOINT == "http://logs:4318/custom"


@pytest.mark.subprocess(
    env={
        "DD_AGENTLESS_ENABLED": "true",
        "DD_API_KEY": "foobarkey",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:9999",
    },
    parametrize={"OTEL_EXPORTER_OTLP_PROTOCOL": ["http/protobuf", "grpc"]},
)
def test_explicit_otlp_settings_win_over_agentless():
    """A user pointing OTLP at their own collector must keep it, agentless or not."""
    import os

    from ddtrace.internal.opentelemetry.metrics import _prepare_agentless_export
    from ddtrace.internal.settings import env
    from ddtrace.internal.settings._opentelemetry import otel_config

    protocol = os.environ["OTEL_EXPORTER_OTLP_PROTOCOL"]
    assert otel_config.exporter.METRICS_PROTOCOL == protocol
    # ddtrace must not override the global endpoint the user set...
    _prepare_agentless_export(
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "OTEL_EXPORTER_OTLP_METRICS_HEADERS", protocol, "metrics"
    )
    # ...nor attach Datadog credentials to a third-party collector.
    assert env.get("OTEL_EXPORTER_OTLP_METRICS_HEADERS") is None
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://collector:9999"
    assert otel_config.exporter.ENDPOINT == "http://collector:9999"


@pytest.mark.subprocess(env={"DD_AGENTLESS_ENABLED": "true", "DD_API_KEY": "foobarkey"})
def test_agentless_otlp_export_carries_the_api_key():
    from ddtrace.internal.opentelemetry.metrics import _prepare_agentless_export
    from ddtrace.internal.settings import env

    _prepare_agentless_export(
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "OTEL_EXPORTER_OTLP_METRICS_HEADERS", "http/protobuf", "metrics"
    )
    assert env.get("OTEL_EXPORTER_OTLP_METRICS_HEADERS") == "dd-api-key=foobarkey"


@pytest.mark.subprocess(
    env={
        "DD_AGENTLESS_ENABLED": "true",
        "DD_API_KEY": "foobarkey",
        "OTEL_TRACES_SPAN_METRICS_ENABLED": "true",
        # Datadog stats are on by default under agentless and would take precedence.
        "DD_TRACE_STATS_COMPUTATION_ENABLED": "0",
    }
)
def test_otlp_trace_metrics_target_the_intake_when_agentless():
    """Client-computed span stats have no agent OTLP receiver to fall back on in agentless mode."""
    from ddtrace.internal.settings._opentelemetry import otel_config

    exporter = otel_config.exporter
    assert exporter.TRACE_METRICS_ENDPOINT == "https://otlp.datadoghq.com/v1/metrics"
    # The intake authenticates with the API key; the agent's receiver does not.
    assert "dd-api-key=foobarkey" in exporter.METRICS_HEADERS


@pytest.mark.subprocess(
    env={
        "DD_AGENTLESS_ENABLED": "true",
        "DD_API_KEY": "foobarkey",
        "OTEL_TRACES_SPAN_METRICS_ENABLED": "true",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318",
        # Datadog stats are on by default under agentless and would take precedence.
        "DD_TRACE_STATS_COMPUTATION_ENABLED": "0",
    }
)
def test_own_collector_keeps_trace_metrics_and_gets_no_credentials():
    from ddtrace.internal.settings._opentelemetry import otel_config

    exporter = otel_config.exporter
    assert exporter.TRACE_METRICS_ENDPOINT == "http://collector:4318/v1/metrics"
    assert "dd-api-key" not in exporter.METRICS_HEADERS


@pytest.mark.subprocess(env={"DD_API_KEY": "foobarkey", "OTEL_TRACES_SPAN_METRICS_ENABLED": "true"})
def test_otlp_trace_metrics_target_the_agent_without_agentless():
    from ddtrace.internal.settings._opentelemetry import otel_config

    exporter = otel_config.exporter
    assert "otlp.datadoghq.com" not in exporter.TRACE_METRICS_ENDPOINT
    assert "dd-api-key" not in exporter.METRICS_HEADERS


@pytest.mark.subprocess(
    env={
        "DD_AGENTLESS_ENABLED": "true",
        "DD_API_KEY": "foobarkey",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4317",
    }
)
def test_custom_collector_keeps_the_http_protocol_default():
    """A custom endpoint does not implicitly select its protocol from its port."""
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert otel_config.exporter.METRICS_PROTOCOL == "http/protobuf"
    assert otel_config.exporter.LOGS_PROTOCOL == "http/protobuf"


@pytest.mark.subprocess(
    env={
        "DD_AGENTLESS_ENABLED": "true",
        "DD_API_KEY": "foobarkey",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "http://collector:4317",
    }
)
def test_signal_specific_collector_keeps_the_http_protocol_default():
    """Only the signal pointed elsewhere opts out; the others still target the intake."""
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert otel_config.exporter.METRICS_PROTOCOL == "http/protobuf"
    assert otel_config.exporter.LOGS_PROTOCOL == "http/protobuf"
    assert otel_config.exporter.METRICS_ENDPOINT == "http://collector:4317"


@pytest.mark.subprocess(
    env={"DD_AGENTLESS_ENABLED": "true", "DD_API_KEY": "foobarkey", "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"}
)
def test_explicit_protocol_survives_agentless():
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert otel_config.exporter.METRICS_PROTOCOL == "grpc"


@pytest.mark.subprocess(
    env={
        "DD_AGENTLESS_ENABLED": "true",
        "DD_API_KEY": "foobarkey",
        "OTEL_EXPORTER_OTLP_METRICS_HEADERS": "x-team=apm,x-env=prod",
    }
)
def test_api_key_is_appended_to_custom_headers_for_the_intake():
    """The intake still needs authenticating; dropping the key over a custom header loses the data."""
    from ddtrace.internal.opentelemetry.metrics import _prepare_agentless_export
    from ddtrace.internal.settings import env

    _prepare_agentless_export(
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "OTEL_EXPORTER_OTLP_METRICS_HEADERS", "http/protobuf", "metrics"
    )
    assert env.get("OTEL_EXPORTER_OTLP_METRICS_HEADERS") == "x-team=apm,x-env=prod,dd-api-key=foobarkey"


@pytest.mark.subprocess(
    env={"DD_AGENTLESS_ENABLED": "true", "DD_API_KEY": "foobarkey", "OTEL_EXPORTER_OTLP_HEADERS": "x-team=apm"}
)
def test_global_custom_headers_are_carried_over_with_the_api_key():
    """Signal-specific headers replace the global ones, so they have to be copied across."""
    from ddtrace.internal.opentelemetry.metrics import _prepare_agentless_export
    from ddtrace.internal.settings import env

    _prepare_agentless_export(
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "OTEL_EXPORTER_OTLP_METRICS_HEADERS", "http/protobuf", "metrics"
    )
    assert env.get("OTEL_EXPORTER_OTLP_METRICS_HEADERS") == "x-team=apm,dd-api-key=foobarkey"


@pytest.mark.subprocess(
    env={
        "DD_AGENTLESS_ENABLED": "true",
        "DD_API_KEY": "foobarkey",
        "OTEL_EXPORTER_OTLP_METRICS_HEADERS": "dd-api-key=set-by-the-user",
    }
)
def test_a_user_supplied_api_key_header_is_left_alone():
    from ddtrace.internal.opentelemetry.metrics import _prepare_agentless_export
    from ddtrace.internal.settings import env

    _prepare_agentless_export(
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "OTEL_EXPORTER_OTLP_METRICS_HEADERS", "http/protobuf", "metrics"
    )
    assert env.get("OTEL_EXPORTER_OTLP_METRICS_HEADERS") == "dd-api-key=set-by-the-user"


@pytest.mark.subprocess(
    env={
        "DD_AGENTLESS_ENABLED": "true",
        "DD_API_KEY": "foobarkey",
        "OTEL_EXPORTER_OTLP_METRICS_HEADERS": "x-team=apm,x-env=prod",
    }
)
def test_signal_headers_keep_custom_entries_and_gain_the_api_key():
    """The native trace-metrics exporter reads these values directly, never the SDK helper.

    Without the key merged in here the intake rejects the metrics as unauthenticated.
    """
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert otel_config.exporter.METRICS_HEADERS == "x-team=apm,x-env=prod,dd-api-key=foobarkey"


@pytest.mark.subprocess(
    env={
        "DD_AGENTLESS_ENABLED": "true",
        "DD_API_KEY": "foobarkey",
        "OTEL_EXPORTER_OTLP_HEADERS": "x-team=apm",
    }
)
def test_global_headers_are_kept_rather_than_replaced_by_the_api_key():
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert otel_config.exporter.METRICS_HEADERS == "x-team=apm,dd-api-key=foobarkey"
    assert otel_config.exporter.LOGS_HEADERS == "x-team=apm,dd-api-key=foobarkey"


@pytest.mark.subprocess(
    env={
        "DD_AGENTLESS_ENABLED": "true",
        "DD_API_KEY": "foobarkey",
        "OTEL_EXPORTER_OTLP_METRICS_HEADERS": "dd-api-key=set-by-the-user",
    }
)
def test_an_api_key_the_user_set_is_not_duplicated():
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert otel_config.exporter.METRICS_HEADERS == "dd-api-key=set-by-the-user"


@pytest.mark.subprocess(
    env={
        "DD_AGENTLESS_ENABLED": "true",
        "DD_API_KEY": "foobarkey",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318",
        "OTEL_EXPORTER_OTLP_HEADERS": "x-team=apm",
    }
)
def test_a_collector_of_your_own_gets_your_headers_and_no_api_key():
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert otel_config.exporter.METRICS_HEADERS == "x-team=apm"
    assert "dd-api-key" not in otel_config.exporter.LOGS_HEADERS


@pytest.mark.parametrize("signal", ["logs", "metrics"])
@pytest.mark.parametrize(
    "source",
    # The environment variable that selects each stable configuration file, or None for the environment itself
    [None, "_DD_SC_LOCAL_FILE_OVERRIDE", "_DD_SC_MANAGED_FILE_OVERRIDE"],
    ids=["env", "local_stable_config", "fleet_stable_config"],
)
@pytest.mark.parametrize("global_endpoint", [False, True], ids=["signal_endpoint", "global_endpoint"])
def test_a_collector_of_your_own_for_one_signal_gets_no_api_key(
    run_python_code_in_subprocess, tmp_path, signal, source, global_endpoint
):
    """An endpoint, from any source, replaces the intake as destination, so it must not receive the API key."""
    endpoint_env_var = f"OTEL_EXPORTER_OTLP_{signal.upper()}_ENDPOINT"
    headers_env_var = f"OTEL_EXPORTER_OTLP_{signal.upper()}_HEADERS"
    endpoint = f"http://collector:4318/v1/{signal}"
    if global_endpoint:
        configured_env_var, configured_endpoint = "OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318"
    else:
        configured_env_var, configured_endpoint = endpoint_env_var, endpoint
    env = {name: value for name, value in os.environ.items() if not name.startswith(("OTEL_", "DD_SITE"))}
    env.update({"DD_AGENTLESS_ENABLED": "true", "DD_API_KEY": "foobarkey"})
    if source is None:
        env[configured_env_var] = configured_endpoint
    else:
        stable_config = tmp_path / "application_monitoring.yaml"
        stable_config.write_text(f"apm_configuration_default:\n  {configured_env_var}: {configured_endpoint}\n")
        env[source] = str(stable_config)
    code = f"""
from ddtrace.internal.opentelemetry.{signal} import _prepare_agentless_export
from ddtrace.internal.settings import env
from ddtrace.internal.settings._opentelemetry import otel_config

exporter = otel_config.exporter
_prepare_agentless_export("{endpoint_env_var}", "{headers_env_var}", "http/protobuf", "{signal}")
assert exporter.{signal.upper()}_ENDPOINT == "{endpoint}", exporter.{signal.upper()}_ENDPOINT
# The OpenTelemetry SDK exporter reads its headers from the environment
assert env.get("{headers_env_var}") is None, env.get("{headers_env_var}")
assert "dd-api-key" not in exporter.{signal.upper()}_HEADERS, exporter.{signal.upper()}_HEADERS
"""
    if signal == "metrics":
        # The trace-metrics exporter shares the metrics headers, so it follows the metrics endpoint
        code += f'assert exporter.TRACE_METRICS_ENDPOINT == "{endpoint}", exporter.TRACE_METRICS_ENDPOINT\n'

    out, err, status, _ = run_python_code_in_subprocess(code, env=env)
    assert status == 0, (out, err)


@pytest.mark.parametrize(
    "source,variable,value,expected",
    [
        (
            "_DD_SC_LOCAL_FILE_OVERRIDE",
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
            "http://collector:4318/traces",
            "http://collector:4318/traces",
        ),
        (
            "_DD_SC_MANAGED_FILE_OVERRIDE",
            "OTEL_EXPORTER_OTLP_ENDPOINT",
            "http://collector:4318",
            "http://collector:4318/v1/traces",
        ),
    ],
    ids=["local_traces_endpoint", "fleet_global_endpoint"],
)
def test_otlp_traces_endpoint_from_stable_config(
    run_python_code_in_subprocess, tmp_path, source, variable, value, expected
):
    """The OTLP traces export reads its endpoint from the stable configuration files too."""
    stable_config = tmp_path / "application_monitoring.yaml"
    stable_config.write_text(f"apm_configuration_default:\n  {variable}: {value}\n  OTEL_TRACES_EXPORTER: otlp\n")
    env = {name: value for name, value in os.environ.items() if not name.startswith(("OTEL_", "DD_TRACE_AGENT"))}
    env[source] = str(stable_config)
    code = f"""
from ddtrace.internal.settings._agent import config as agent_config
from ddtrace.internal.settings._opentelemetry import otel_config

assert agent_config.trace_otlp_export_enabled is True
assert otel_config.exporter.TRACES_ENDPOINT == "{expected}", otel_config.exporter.TRACES_ENDPOINT
"""
    out, err, status, _ = run_python_code_in_subprocess(code, env=env)
    assert status == 0, (out, err)


def test_otlp_exporter_settings_of_other_signals_stay_in_the_environment(run_python_code_in_subprocess, tmp_path):
    """Setting up the metrics exporter doesn't overwrite the logs exporter settings that ddtrace already set up, like
    the API key that an agentless logs export adds to the logs headers.
    """
    stable_config = tmp_path / "application_monitoring.yaml"
    stable_config.write_text(
        "apm_configuration_default:\n"
        "  OTEL_EXPORTER_OTLP_LOGS_HEADERS: x-team=apm\n"
        "  OTEL_EXPORTER_OTLP_METRICS_HEADERS: x-team=metrics\n"
        "  OTEL_EXPORTER_OTLP_TIMEOUT: '1234'\n"
    )
    env = {name: value for name, value in os.environ.items() if not name.startswith("OTEL_")}
    env["_DD_SC_MANAGED_FILE_OVERRIDE"] = str(stable_config)
    code = """
from ddtrace.internal.opentelemetry.utils import export_otlp_exporter_settings
from ddtrace.internal.settings import env

env["OTEL_EXPORTER_OTLP_LOGS_HEADERS"] = "x-team=apm,dd-api-key=foobarkey"
export_otlp_exporter_settings("METRICS")
logs_headers = env["OTEL_EXPORTER_OTLP_LOGS_HEADERS"]
assert logs_headers == "x-team=apm,dd-api-key=foobarkey", logs_headers
assert env["OTEL_EXPORTER_OTLP_METRICS_HEADERS"] == "x-team=metrics", env.get("OTEL_EXPORTER_OTLP_METRICS_HEADERS")
assert env["OTEL_EXPORTER_OTLP_TIMEOUT"] == "1234", env.get("OTEL_EXPORTER_OTLP_TIMEOUT")
"""
    out, err, status, _ = run_python_code_in_subprocess(code, env=env)
    assert status == 0, (out, err)


def test_an_empty_stable_config_endpoint_doesnt_hide_the_environment_one(run_python_code_in_subprocess, tmp_path):
    """The SDK exporter sends to the endpoint of the environment, even if the fleet stable configuration file, which
    takes precedence over it, sets the endpoint to an empty value: that collector must not receive the API key.
    """
    stable_config = tmp_path / "application_monitoring.yaml"
    stable_config.write_text('apm_configuration_default:\n  OTEL_EXPORTER_OTLP_LOGS_ENDPOINT: ""\n')
    env = {name: value for name, value in os.environ.items() if not name.startswith(("OTEL_", "DD_SITE"))}
    env.update(
        {
            "DD_AGENTLESS_ENABLED": "true",
            "DD_API_KEY": "foobarkey",
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": "http://collector:4318/v1/logs",
            "_DD_SC_MANAGED_FILE_OVERRIDE": str(stable_config),
        }
    )
    code = """
from ddtrace.internal.opentelemetry.logs import _prepare_agentless_export
from ddtrace.internal.settings import env

_prepare_agentless_export(
    "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "OTEL_EXPORTER_OTLP_LOGS_HEADERS", "http/protobuf", "logs"
)
assert env.get("OTEL_EXPORTER_OTLP_LOGS_HEADERS") is None, env.get("OTEL_EXPORTER_OTLP_LOGS_HEADERS")
"""

    out, err, status, _ = run_python_code_in_subprocess(code, env=env)
    assert status == 0, (out, err)


@pytest.mark.subprocess(
    env={
        "DD_AGENTLESS_ENABLED": "true",
        "DD_API_KEY": "foobarkey",
        "OTEL_TRACES_SPAN_METRICS_ENABLED": "true",
        "DD_TRACE_STATS_COMPUTATION_ENABLED": "0",
        "OTEL_EXPORTER_OTLP_METRICS_HEADERS": "x-team=apm",
    }
)
def test_native_trace_metrics_exporter_sends_custom_headers_and_the_api_key():
    """End of the chain: what the exporter is handed, not just what the config derives."""
    from ddtrace.internal.settings._opentelemetry import otel_config
    from ddtrace.internal.writer.writer import _parse_otlp_headers
    from ddtrace.trace import tracer

    writer = tracer._span_aggregator.writer
    assert writer._otlp_metrics_endpoint == "https://otlp.datadoghq.com/v1/metrics"

    # This is the value, and the parse of it, that _build_exporter_builder hands to libdatadog.
    headers = dict(_parse_otlp_headers(otel_config.exporter.METRICS_HEADERS))
    assert headers["x-team"] == "apm"
    assert headers["dd-api-key"] == "foobarkey"


@pytest.mark.subprocess(
    env={
        "DD_LOGS_OTEL_ENABLED": "false",
        "DD_METRICS_OTEL_ENABLED": "false",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
        "DD_TRACE_LOGGING_RATE": "0",
        "OTEL_EXPORTER_OTLP_COMPRESSION": "invalid-global-compression",
        "OTEL_EXPORTER_OTLP_LOGS_COMPRESSION": "invalid-logs-compression",
        "OTEL_EXPORTER_OTLP_METRICS_COMPRESSION": "invalid-metrics-compression",
    },
    err=lambda err: err.count("Falling back") == 4
    and "OpenTelemetry Logs exporter protocol 'http/json'" in err
    and "OpenTelemetry Metrics exporter protocol 'http/json'" in err
    and "invalid-logs-compression" in err
    and "invalid-metrics-compression" in err
    and "invalid-global-compression" not in err,
)
def test_global_json_protocol_and_invalid_compression_warn_for_disabled_signals():
    from ddtrace.internal.settings._opentelemetry import otel_config

    assert otel_config.exporter.TRACES_PROTOCOL == "http/json"
    for signal in ("LOGS", "METRICS"):
        assert getattr(otel_config.exporter, signal + "_PROTOCOL") == "http/protobuf"
        assert getattr(otel_config.exporter, signal + "_COMPRESSION") == "none"


@pytest.mark.subprocess(
    env={"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc", "DD_TRACE_LOGGING_RATE": "0"},
    parametrize={
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": ["HTTP/PROTOBUF", "unsupported", "http/json"],
        "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": ["HTTP/PROTOBUF", "unsupported", "http/json"],
    },
)
def test_log_and_metric_protocol_fallback_uses_http_endpoint():
    from contextlib import redirect_stderr
    from io import StringIO
    import os

    stderr = StringIO()
    with redirect_stderr(stderr):
        from ddtrace.internal.settings._opentelemetry import otel_config

    expected_warnings = "".join(
        f"OpenTelemetry {signal.title()} exporter protocol {protocol!r} is not supported. "
        "Falling back to 'http/protobuf'.\n"
        for signal in ("LOGS", "METRICS")
        if (protocol := os.environ["OTEL_EXPORTER_OTLP_" + signal + "_PROTOCOL"]) != "HTTP/PROTOBUF"
    )
    assert stderr.getvalue() == expected_warnings
    for signal in ("LOGS", "METRICS"):
        assert getattr(otel_config.exporter, signal + "_PROTOCOL") == "http/protobuf"
        assert getattr(otel_config.exporter, signal + "_ENDPOINT").endswith(":4318/v1/" + signal.lower())
    assert otel_config.exporter.TRACES_PROTOCOL == "grpc"


@pytest.mark.subprocess(
    env={"DD_TRACE_LOGGING_RATE": "0"},
    parametrize={"OTEL_EXPORTER_OTLP_PROTOCOL": ["HTTP/PROTOBUF", " HTTP/PROTOBUF ", "unsupported", "http/json"]},
)
def test_global_otlp_protocol_fallback_uses_http_endpoint():
    from contextlib import redirect_stderr
    from io import StringIO
    import os

    stderr = StringIO()
    with redirect_stderr(stderr):
        from ddtrace.internal.settings._opentelemetry import otel_config

    protocol = os.environ["OTEL_EXPORTER_OTLP_PROTOCOL"]
    expected_warnings = "".join(
        f"OpenTelemetry {signal} exporter protocol {protocol!r} is not supported. Falling back to 'http/protobuf'.\n"
        for signal in ("Logs", "Metrics")
        if protocol in ("unsupported", "http/json")
    )
    assert stderr.getvalue() == expected_warnings
    for signal in ("LOGS", "METRICS"):
        assert getattr(otel_config.exporter, signal + "_PROTOCOL") == "http/protobuf"
        assert getattr(otel_config.exporter, signal + "_ENDPOINT").endswith(":4318/v1/" + signal.lower())


@pytest.mark.parametrize("signal", ["LOGS", "METRICS"])
@pytest.mark.parametrize("signal_specific", [False, True])
@pytest.mark.parametrize(
    "local_value,env_value,fleet_value,protocol,expected,invalid_value",
    [
        (None, None, None, "http/protobuf", "none", None),
        (" GZIP ", None, None, "http/protobuf", "gzip", None),
        ("invalid-local", None, None, "http/protobuf", "none", "invalid-local"),
        ("gzip", "none", None, "http/protobuf", "none", None),
        ("none", "gzip", "none", "http/protobuf", "none", None),
        ("none", "none", " GZIP ", "grpc", "gzip", None),
        ("gzip", "gzip", "invalid-fleet", "grpc", "none", "invalid-fleet"),
        ("deflate", None, None, "http/protobuf", "deflate", None),
        (None, None, "deflate", "grpc", "none", "deflate"),
    ],
)
def test_otlp_compression_stable_config_sources(
    signal,
    signal_specific,
    local_value,
    env_value,
    fleet_value,
    protocol,
    expected,
    invalid_value,
    tmp_path,
    run_python_code_in_subprocess,
):
    import os

    env = os.environ.copy()
    for key in ("COMPRESSION", "LOGS_COMPRESSION", "METRICS_COMPRESSION"):
        env.pop("OTEL_EXPORTER_OTLP_" + key, None)
    variable = "OTEL_EXPORTER_OTLP_" + (signal + "_" if signal_specific else "") + "COMPRESSION"
    for source, value, override in (
        ("local", local_value, "_DD_SC_LOCAL_FILE_OVERRIDE"),
        ("fleet", fleet_value, "_DD_SC_MANAGED_FILE_OVERRIDE"),
    ):
        config_file = tmp_path / (source + ".yaml")
        if value is not None:
            config_file.write_text(f"apm_configuration_default:\n  {variable}: {value!r}\n")
        env[override] = str(config_file)
    if env_value is not None:
        env[variable] = env_value
    env["OTEL_EXPORTER_OTLP_PROTOCOL"] = protocol
    other_signal = "METRICS" if signal == "LOGS" else "LOGS"
    env["OTEL_EXPORTER_OTLP_" + other_signal + "_COMPRESSION"] = "none"
    env["DD_LOGS_OTEL_ENABLED"] = "false"
    env["DD_METRICS_OTEL_ENABLED"] = "false"
    env["DD_INSTRUMENTATION_TELEMETRY_ENABLED"] = "false"
    env["DD_TRACE_LOGGING_RATE"] = "0"
    stdout, stderr, status, _ = run_python_code_in_subprocess(
        code=(
            "from ddtrace.internal.settings._opentelemetry import otel_config\n"
            f"print(otel_config.exporter.{signal}_COMPRESSION)\n"
        ),
        env=env,
    )
    assert status == 0, (stdout, stderr)
    assert stdout.decode().strip() == expected
    expected_warning = ""
    if invalid_value is not None:
        expected_warning = (
            f"Unsupported value {invalid_value!r} for {variable} with {protocol} export. "
            "Falling back to no compression.\n"
        )
    assert stderr.decode() == expected_warning


@pytest.mark.parametrize("signal", ["LOGS", "METRICS"])
@pytest.mark.parametrize(
    "signal_source,signal_value,global_source,global_value,expected,invalid_value",
    [
        ("local", "gzip", "env", "none", "gzip", None),
        ("env", "gzip", "fleet", "none", "gzip", None),
        ("local", "invalid-signal", "env", "gzip", "none", "invalid-signal"),
        ("fleet", "none", "env", "gzip", "none", None),
    ],
)
def test_otlp_compression_signal_precedence_across_sources(
    signal,
    signal_source,
    signal_value,
    global_source,
    global_value,
    expected,
    invalid_value,
    tmp_path,
    run_python_code_in_subprocess,
):
    import os

    env = os.environ.copy()
    for key in ("COMPRESSION", "LOGS_COMPRESSION", "METRICS_COMPRESSION"):
        env.pop("OTEL_EXPORTER_OTLP_" + key, None)
    variable = "OTEL_EXPORTER_OTLP_" + signal + "_COMPRESSION"
    files = {"local": {}, "fleet": {}}
    for source, key, value in (
        (signal_source, variable, signal_value),
        (global_source, "OTEL_EXPORTER_OTLP_COMPRESSION", global_value),
    ):
        if source == "env":
            env[key] = value
        else:
            files[source][key] = value
    for source, override in (("local", "_DD_SC_LOCAL_FILE_OVERRIDE"), ("fleet", "_DD_SC_MANAGED_FILE_OVERRIDE")):
        config_file = tmp_path / (source + ".yaml")
        if files[source]:
            config_file.write_text(
                "apm_configuration_default:\n"
                + "".join(f"  {key}: {value!r}\n" for key, value in files[source].items())
            )
        env[override] = str(config_file)
    env["OTEL_EXPORTER_OTLP_PROTOCOL"] = "http/protobuf"
    env["DD_LOGS_OTEL_ENABLED"] = "false"
    env["DD_METRICS_OTEL_ENABLED"] = "false"
    env["DD_INSTRUMENTATION_TELEMETRY_ENABLED"] = "false"
    env["DD_TRACE_LOGGING_RATE"] = "0"
    stdout, stderr, status, _ = run_python_code_in_subprocess(
        code=(
            "from ddtrace.internal.settings._opentelemetry import otel_config\n"
            f"print(otel_config.exporter.{signal}_COMPRESSION)\n"
        ),
        env=env,
    )
    assert status == 0, (stdout, stderr)
    assert stdout.decode().strip() == expected
    expected_warning = ""
    if invalid_value is not None:
        expected_warning = (
            f"Unsupported value {invalid_value!r} for {variable} with http/protobuf export. "
            "Falling back to no compression.\n"
        )
    assert stderr.decode() == expected_warning

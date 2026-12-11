"""DD_SDK_MODE=otel changes the defaults of the settings that enable OpenTelemetry mode. Explicit values still win."""

import json
import os
from unittest import mock

import pytest

from ddtrace.internal.settings import _config as settings_config
from ddtrace.internal.settings import _core as settings_core
from ddtrace.internal.settings._agent import AgentConfig
from ddtrace.internal.settings._agent import _parse_sdk_mode
from ddtrace.internal.settings._config import Config


# The settings that DD_SDK_MODE replaces, and the ones that change what they do, so that each test starts from their
# defaults
MODE_SETTINGS = (
    "DD_SDK_MODE",
    "OTEL_TRACES_EXPORTER",
    "DD_TRACE_OTEL_ENABLED",
    "DD_TRACE_OTEL_SEMANTICS_ENABLED",
    "DD_METRICS_OTEL_ENABLED",
    "DD_LOGS_OTEL_ENABLED",
    "OTEL_SDK_DISABLED",
    "OTEL_METRICS_EXPORTER",
    "OTEL_LOGS_EXPORTER",
    "DD_TRACE_ENABLED",
    "DD_TRACE_AGENT_PROTOCOL_VERSION",
    "DD_TRACE_API_VERSION",
)

EFFECTIVE_SETTINGS_CODE = """
import json

from ddtrace import config
from ddtrace.internal.settings._agent import config as agent_config

print(
    json.dumps(
        {
            "sdk_mode": config._sdk_mode,
            "tracing": config._tracing_enabled,
            "otlp_traces": agent_config.trace_otlp_export_enabled,
            "otel_tracing_api": config._otel_trace_enabled,
            "otel_semantics": config._otel_trace_semantics_enabled,
            "otel_metrics": config._otel_metrics_enabled,
            "otel_logs": config._otel_logs_enabled,
        }
    )
)
"""

DATADOG_MODE = {
    "sdk_mode": "datadog",
    "tracing": True,
    "otlp_traces": False,
    "otel_tracing_api": False,
    "otel_semantics": False,
    "otel_metrics": False,
    "otel_logs": False,
}
OTEL_MODE = {
    "sdk_mode": "otel",
    "tracing": True,
    "otlp_traces": True,
    "otel_tracing_api": True,
    "otel_semantics": True,
    "otel_metrics": True,
    "otel_logs": True,
}


@pytest.fixture
def effective_settings(run_python_code_in_subprocess):
    """Return the effective settings of a process started with env, and its standard error.

    The settings of MODE_SETTINGS are unset unless env sets them. A None value in env leaves its setting unset.
    """

    def _effective_settings(env):
        process_env = {name: value for name, value in os.environ.items() if name not in MODE_SETTINGS}
        process_env.update({name: value for name, value in env.items() if value is not None})
        out, err, status, _ = run_python_code_in_subprocess(EFFECTIVE_SETTINGS_CODE, env=process_env)
        assert status == 0, (out, err)
        return json.loads(out), err

    return _effective_settings


@pytest.fixture
def mode_settings_unset(monkeypatch):
    for name in MODE_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    # Restored after the test, as the tracer configuration sets it when OpenTelemetry mode is enabled
    monkeypatch.delenv("OTEL_PYTHON_CONTEXT", raising=False)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("otel", "otel"),
        ("OTEL", "otel"),
        (" otel ", "otel"),
        ("opentelemetry", "otel"),
        ("OpenTelemetry", "otel"),
        ("datadog", "datadog"),
        ("DataDog", "datadog"),
        ("", "datadog"),
        ("  ", "datadog"),
        ("invalid", None),
        ("otel,datadog", None),
    ],
)
def test_parse_sdk_mode(value, expected):
    assert _parse_sdk_mode(value) == expected


@pytest.mark.parametrize("sdk_mode", ["otel", "OTEL", " otel ", "opentelemetry", "OpenTelemetry"])
def test_otel_mode_enables_opentelemetry_mode(effective_settings, sdk_mode):
    settings, err = effective_settings({"DD_SDK_MODE": sdk_mode})

    assert settings == OTEL_MODE
    assert err == b""


@pytest.mark.parametrize("sdk_mode", [None, "", "datadog", "DATADOG", " datadog "])
def test_datadog_mode_keeps_datadog_defaults(effective_settings, sdk_mode):
    settings, err = effective_settings({"DD_SDK_MODE": sdk_mode})

    assert settings == DATADOG_MODE
    assert err == b""


def test_invalid_sdk_mode_warns_and_uses_datadog_mode(effective_settings):
    settings, err = effective_settings({"DD_SDK_MODE": "not-a-mode"})

    assert settings == DATADOG_MODE
    assert err == (
        b"DD_SDK_MODE is set to the invalid value 'not-a-mode'. Valid values are 'datadog' and 'otel' (or its alias "
        b"'opentelemetry'). Using 'datadog'.\n"
    )


@pytest.mark.parametrize(
    "env,disabled",
    [
        ({"DD_TRACE_OTEL_ENABLED": "false"}, {"otel_tracing_api"}),
        # OTLP stays the default trace exporter of the mode
        ({"DD_TRACE_OTEL_SEMANTICS_ENABLED": "false"}, {"otel_semantics"}),
        ({"DD_METRICS_OTEL_ENABLED": "false"}, {"otel_metrics"}),
        ({"OTEL_METRICS_EXPORTER": "none"}, {"otel_metrics"}),
        ({"DD_LOGS_OTEL_ENABLED": "false"}, {"otel_logs"}),
        ({"OTEL_LOGS_EXPORTER": "none"}, {"otel_logs"}),
    ],
)
def test_explicit_settings_take_precedence_over_otel_mode(effective_settings, env, disabled):
    settings, err = effective_settings({"DD_SDK_MODE": "otel", **env})

    assert settings == {**OTEL_MODE, **{name: False for name in disabled}}
    assert err == b""


def test_explicit_traces_exporter_takes_precedence_over_otel_mode(effective_settings):
    settings, err = effective_settings({"DD_SDK_MODE": "otel", "OTEL_TRACES_EXPORTER": "none"})

    # OTEL_TRACES_EXPORTER=none disables tracing, so neither protocol exports traces. otlp_traces stays true, as
    # OpenTelemetry semantics, which the mode enables, select OTLP export even with OTEL_TRACES_EXPORTER=none, like
    # DD_TRACE_OTEL_SEMANTICS_ENABLED=true does without the mode.
    assert settings["tracing"] is False
    assert settings["otel_metrics"] is True
    assert settings["otel_logs"] is True
    assert err == b""


def test_otel_sdk_disabled_takes_precedence_over_otel_mode(effective_settings):
    settings, err = effective_settings({"DD_SDK_MODE": "otel", "OTEL_SDK_DISABLED": "true"})

    # The mode still sets the default of the semantics, which OTEL_SDK_DISABLED doesn't change
    assert settings == {
        **OTEL_MODE,
        "tracing": False,
        "otel_tracing_api": False,
        "otel_metrics": False,
        "otel_logs": False,
    }
    assert err == b""


def _read_otel_mode_settings():
    """Read the settings of OpenTelemetry mode with the agent and tracer configurations, from the current sources."""
    agent_config = AgentConfig()
    # The tracer configuration reads the mode from the agent configuration, which it imports, built at import
    with mock.patch.object(settings_config, "agent_config", agent_config):
        tracer_config = Config()
    return {
        "otlp_traces": agent_config.trace_otlp_export_enabled,
        "otel_semantics": agent_config.trace_otel_semantics_enabled,
        "otel_tracing_api": tracer_config._otel_trace_enabled,
    }


@pytest.mark.usefixtures("mode_settings_unset")
@pytest.mark.parametrize(
    "stable_config", [settings_core.LOCAL_CONFIG, settings_core.FLEET_CONFIG], ids=["local", "fleet"]
)
def test_stable_config_enables_otel_mode(stable_config):
    # The readers share the dictionaries of the stable configuration files, read at import: adding DD_SDK_MODE to one
    # for the duration of the test is like setting it in that file
    with mock.patch.dict(stable_config, {"DD_SDK_MODE": "otel"}):
        settings = _read_otel_mode_settings()

    assert settings == {"otlp_traces": True, "otel_semantics": True, "otel_tracing_api": True}


@pytest.mark.usefixtures("mode_settings_unset")
@pytest.mark.parametrize(
    "fleet,env,local",
    [
        pytest.param({"DD_SDK_MODE": "otel"}, {"DD_TRACE_OTEL_SEMANTICS_ENABLED": "false"}, {}, id="mode-fleet-env"),
        pytest.param({}, {"DD_SDK_MODE": "otel"}, {"DD_TRACE_OTEL_SEMANTICS_ENABLED": "false"}, id="mode-env-local"),
        pytest.param({"DD_SDK_MODE": "otel"}, {}, {"DD_TRACE_OTEL_SEMANTICS_ENABLED": "false"}, id="mode-fleet-local"),
    ],
)
def test_explicit_setting_from_lower_precedence_source_takes_precedence(monkeypatch, fleet, env, local):
    # The mode only changes defaults, so an explicit value wins from any source
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with (
        mock.patch.dict(settings_core.FLEET_CONFIG, fleet),
        mock.patch.dict(settings_core.LOCAL_CONFIG, local),
    ):
        settings = _read_otel_mode_settings()

    # The mode still exports traces over OTLP, but with Datadog semantics
    assert settings == {"otlp_traces": True, "otel_semantics": False, "otel_tracing_api": True}


@pytest.mark.usefixtures("mode_settings_unset")
@pytest.mark.parametrize(
    "fleet,env,local,expected",
    [
        pytest.param({"DD_SDK_MODE": "otel"}, {"DD_SDK_MODE": "datadog"}, {}, True, id="fleet-over-env"),
        pytest.param({}, {"DD_SDK_MODE": "datadog"}, {"DD_SDK_MODE": "otel"}, False, id="env-over-local"),
        # Like for other settings, an invalid value falls back to the default, not to the sources of lower precedence
        pytest.param({"DD_SDK_MODE": "invalid"}, {"DD_SDK_MODE": "otel"}, {}, False, id="invalid-fleet-over-env"),
    ],
)
def test_sdk_mode_follows_the_precedence_of_its_sources(monkeypatch, fleet, env, local, expected):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with (
        mock.patch.dict(settings_core.FLEET_CONFIG, fleet),
        mock.patch.dict(settings_core.LOCAL_CONFIG, local),
    ):
        settings = _read_otel_mode_settings()

    assert settings == {"otlp_traces": expected, "otel_semantics": expected, "otel_tracing_api": expected}


@pytest.mark.usefixtures("mode_settings_unset")
def test_otel_mode_semantics_default_has_the_default_origin():
    with mock.patch.dict(os.environ, {"DD_SDK_MODE": "otel"}):
        agent_config = AgentConfig()

    # The raw setting stays unset, so the mode decides the value, with the default origin
    assert agent_config._trace_otel_semantics_enabled is None
    assert agent_config.trace_otel_semantics_enabled is True
    assert agent_config.value_source("DD_TRACE_OTEL_SEMANTICS_ENABLED") == "default"


@pytest.mark.parametrize("semantics", [None, "false"])
@pytest.mark.parametrize(
    "protocol_settings,ignored",
    [
        ({"DD_TRACE_AGENT_PROTOCOL_VERSION": "v0.4"}, b"DD_TRACE_AGENT_PROTOCOL_VERSION"),
        ({"DD_TRACE_API_VERSION": "v0.4"}, b"DD_TRACE_API_VERSION"),
        (
            {"DD_TRACE_AGENT_PROTOCOL_VERSION": "v0.4", "DD_TRACE_API_VERSION": "v0.4"},
            b"DD_TRACE_AGENT_PROTOCOL_VERSION and DD_TRACE_API_VERSION",
        ),
    ],
)
def test_otel_mode_takes_precedence_over_datadog_protocol_settings(
    effective_settings, semantics, protocol_settings, ignored
):
    env = {"DD_SDK_MODE": "otel", **protocol_settings}
    if semantics is not None:
        env["DD_TRACE_OTEL_SEMANTICS_ENABLED"] = semantics
    settings, err = effective_settings(env)

    assert settings["otlp_traces"] is True
    assert err == (
        b"Ignoring " + ignored + b": DD_SDK_MODE=otel exports traces over OTLP, and the settings of the Datadog trace "
        b"protocol are not supported in OpenTelemetry mode.\n"
    )


def test_datadog_protocol_settings_without_otel_mode_dont_warn(effective_settings):
    settings, err = effective_settings({"DD_TRACE_AGENT_PROTOCOL_VERSION": "v0.4", "OTEL_TRACES_EXPORTER": "otlp"})

    # As without DD_SDK_MODE, the Datadog protocol setting turns OTLP export off
    assert settings["otlp_traces"] is False
    assert err == b""


def test_disabled_trace_export_with_datadog_protocol_settings_doesnt_warn(effective_settings):
    env = {
        "DD_SDK_MODE": "otel",
        "DD_TRACE_OTEL_SEMANTICS_ENABLED": "false",
        "OTEL_TRACES_EXPORTER": "none",
        "DD_TRACE_AGENT_PROTOCOL_VERSION": "v0.4",
    }
    settings, err = effective_settings(env)

    # Traces aren't exported, so the Datadog protocol setting doesn't conflict with OTLP export
    assert settings["tracing"] is False
    assert settings["otlp_traces"] is False
    assert err == b""


@pytest.mark.parametrize(
    "env,semantics",
    [
        ({}, b"OpenTelemetry"),
        # OTLP stays the default trace exporter of the mode
        ({"DD_TRACE_OTEL_SEMANTICS_ENABLED": "false"}, b"Datadog"),
    ],
)
def test_trace_enabled_with_otel_sdk_disabled_in_otel_mode_warns(effective_settings, env, semantics):
    settings, err = effective_settings(
        {"DD_SDK_MODE": "otel", "OTEL_SDK_DISABLED": "true", "DD_TRACE_ENABLED": "true", **env}
    )

    # DD_TRACE_ENABLED=true turns tracing back on, with the trace exporter of the mode
    assert settings["tracing"] is True
    assert settings["otlp_traces"] is True
    assert settings["otel_tracing_api"] is False
    assert settings["otel_metrics"] is False
    assert settings["otel_logs"] is False
    assert err == (
        b"DD_SDK_MODE=otel, OTEL_SDK_DISABLED=true and DD_TRACE_ENABLED=true are set together, which is not supported: "
        b"tracing is enabled, but the OpenTelemetry tracing API, metrics and logs are disabled. Traces are exported "
        b"over OTLP, with " + semantics + b" semantics.\n"
    )


def test_trace_enabled_with_otel_sdk_disabled_without_otel_mode_doesnt_warn(effective_settings):
    settings, err = effective_settings({"OTEL_SDK_DISABLED": "true", "DD_TRACE_ENABLED": "true"})

    assert settings == DATADOG_MODE
    assert err == b""

import os
from unittest import mock

import pytest


@pytest.mark.subprocess(env={"DD_TRACE_NATIVE_SPAN_EVENTS": None, "OTEL_TRACES_EXPORTER": None})
def test_trace_native_span_events_default_false():
    from ddtrace.internal.settings._agent import config

    assert config.trace_native_span_events is False


@pytest.mark.subprocess(env={"OTEL_TRACES_EXPORTER": "otlp", "DD_TRACE_NATIVE_SPAN_EVENTS": None}, err=None)
def test_trace_native_span_events_auto_enabled_with_otlp_exporter():
    from ddtrace.internal.settings._agent import config

    assert config.trace_native_span_events is True


@pytest.mark.subprocess(env={"OTEL_TRACES_EXPORTER": "OTLP", "DD_TRACE_NATIVE_SPAN_EVENTS": None}, err=None)
def test_trace_native_span_events_auto_enabled_case_insensitive():
    from ddtrace.internal.settings._agent import config

    assert config.trace_native_span_events is True


@pytest.mark.subprocess(env={"OTEL_TRACES_EXPORTER": "none", "DD_TRACE_NATIVE_SPAN_EVENTS": None})
def test_trace_native_span_events_not_enabled_with_non_otlp_exporter():
    from ddtrace.internal.settings._agent import config

    assert config.trace_native_span_events is False


@pytest.mark.subprocess(env={"OTEL_TRACES_EXPORTER": "otlp", "DD_TRACE_NATIVE_SPAN_EVENTS": "false"}, err=None)
def test_trace_native_span_events_otlp_always_enabled():
    from ddtrace.internal.settings._agent import config

    assert config.trace_native_span_events is True


@pytest.mark.subprocess(env={"OTEL_TRACES_EXPORTER": None, "DD_TRACE_NATIVE_SPAN_EVENTS": "true"}, err=None)
def test_trace_native_span_events_user_true_without_otlp():
    from ddtrace.internal.settings._agent import config

    assert config.trace_native_span_events is True


@pytest.mark.parametrize("exporters", ["otlp,zipkin", "console,otlp", " OTLP , console ", "none,otlp", "otlp,"])
def test_trace_otlp_export_enabled_with_otlp_in_exporter_list(run_python_code_in_subprocess, exporters):
    env = os.environ.copy()
    env.pop("DD_TRACE_NATIVE_SPAN_EVENTS", None)
    env["OTEL_TRACES_EXPORTER"] = exporters
    out, err, status, _ = run_python_code_in_subprocess(
        """
from ddtrace.internal.settings._agent import config

assert config.trace_otlp_export_enabled is True
assert config.trace_native_span_events is True
""",
        env=env,
    )
    assert status == 0, (out, err)


@pytest.mark.parametrize("exporters", ["console", "zipkin,console", "none,console", "", " , "])
def test_trace_otlp_export_disabled_without_otlp_in_exporter_list(run_python_code_in_subprocess, exporters):
    env = os.environ.copy()
    env.pop("DD_TRACE_NATIVE_SPAN_EVENTS", None)
    env["OTEL_TRACES_EXPORTER"] = exporters
    out, err, status, _ = run_python_code_in_subprocess(
        """
from ddtrace.internal.settings._agent import config

assert config.trace_otlp_export_enabled is False
assert config.trace_native_span_events is False
""",
        env=env,
    )
    assert status == 0, (out, err)


@pytest.mark.subprocess(
    env={"OTEL_TRACES_EXPORTER": "otlp", "DD_TRACE_AGENT_PROTOCOL_VERSION": "v0.4", "DD_TRACE_NATIVE_SPAN_EVENTS": None}
)
def test_trace_native_span_events_not_forced_when_protocol_version_overrides_otlp():
    # When DD_TRACE_AGENT_PROTOCOL_VERSION is set, the writer uses the non-OTLP path,
    # so OTEL_TRACES_EXPORTER=otlp must not force native span events on.
    from ddtrace.internal.settings._agent import config

    assert config.trace_native_span_events is False


@pytest.mark.subprocess(env={"OTEL_TRACES_EXPORTER": "otlp", "DD_TRACE_API_VERSION": "v0.4"})
def test_trace_native_span_events_not_forced_when_api_version_overrides_otlp():
    from ddtrace.internal.settings._agent import config

    assert config.trace_otlp_export_enabled is False
    assert config.trace_native_span_events is False


@pytest.mark.parametrize("source_name", ("LOCAL_CONFIG", "FLEET_CONFIG"))
def test_trace_native_span_events_not_forced_when_stable_api_version_overrides_otlp(source_name):
    from ddtrace.internal.settings import _core as settings_core
    from ddtrace.internal.settings._agent import AgentConfig

    source = getattr(settings_core, source_name)
    with (
        mock.patch.dict(source, {"DD_TRACE_API_VERSION": "v0.4"}),
        mock.patch.dict(os.environ, {"OTEL_TRACES_EXPORTER": "otlp", "DD_TRACE_OTEL_SEMANTICS_ENABLED": "false"}),
    ):
        config = AgentConfig()

    assert config.trace_otlp_export_enabled is False
    assert config.trace_native_span_events is False


@pytest.mark.subprocess(
    env={
        "DD_TRACE_OTEL_SEMANTICS_ENABLED": "true",
        "OTEL_TRACES_EXPORTER": "none",
        "DD_TRACE_AGENT_PROTOCOL_VERSION": "v0.4",
        "DD_TRACE_API_VERSION": "v0.4",
        "DD_TRACE_NATIVE_SPAN_EVENTS": None,
    }
)
def test_trace_native_span_events_otel_semantics_override_agent_protocol():
    from ddtrace.internal.settings._agent import config

    assert config.trace_otlp_export_enabled is True
    assert config.trace_native_span_events is True


@pytest.mark.parametrize(
    "exporters,expected",
    [
        (None, True),
        # A list without otlp or none behaves like an unset one, so the mode's default applies
        ("console", True),
        ("otlp", True),
        ("none", False),
    ],
)
def test_trace_otlp_export_enabled_by_otel_sdk_mode(monkeypatch, exporters, expected):
    from ddtrace.internal.settings._agent import AgentConfig

    for name in ("DD_TRACE_AGENT_PROTOCOL_VERSION", "DD_TRACE_API_VERSION"):
        monkeypatch.delenv(name, raising=False)
    # Semantics force OTLP export, so turn them off to check the default trace exporter of the mode
    monkeypatch.setenv("DD_TRACE_OTEL_SEMANTICS_ENABLED", "false")
    monkeypatch.setenv("DD_SDK_MODE", "otel")
    if exporters is None:
        monkeypatch.delenv("OTEL_TRACES_EXPORTER", raising=False)
    else:
        monkeypatch.setenv("OTEL_TRACES_EXPORTER", exporters)

    config = AgentConfig()

    assert config.trace_otlp_export_enabled is expected


@pytest.mark.parametrize("sdk_mode", [None, "datadog", "invalid"])
def test_trace_otlp_export_disabled_by_default_outside_otel_sdk_mode(monkeypatch, sdk_mode):
    from ddtrace.internal.settings._agent import AgentConfig

    # Unset, so that the mode decides the default of the semantics, which would force OTLP export
    for name in ("OTEL_TRACES_EXPORTER", "DD_TRACE_OTEL_SEMANTICS_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    if sdk_mode is None:
        monkeypatch.delenv("DD_SDK_MODE", raising=False)
    else:
        monkeypatch.setenv("DD_SDK_MODE", sdk_mode)

    config = AgentConfig()

    assert config.trace_otlp_export_enabled is False


@pytest.mark.parametrize(
    "protocol_settings",
    [
        {"DD_TRACE_AGENT_PROTOCOL_VERSION": "v0.4"},
        {"DD_TRACE_API_VERSION": "v0.4"},
        {"DD_TRACE_AGENT_PROTOCOL_VERSION": "v0.4", "DD_TRACE_API_VERSION": "v0.5"},
    ],
)
@pytest.mark.parametrize("traces_exporter", [None, "otlp"])
def test_otel_sdk_mode_takes_precedence_over_datadog_protocol_settings(monkeypatch, protocol_settings, traces_exporter):
    from ddtrace.internal.settings._agent import AgentConfig

    for name in ("DD_TRACE_AGENT_PROTOCOL_VERSION", "DD_TRACE_API_VERSION"):
        monkeypatch.delenv(name, raising=False)
    # Semantics already take precedence over these settings, so turn them off to check the mode on its own
    monkeypatch.setenv("DD_TRACE_OTEL_SEMANTICS_ENABLED", "false")
    monkeypatch.setenv("DD_SDK_MODE", "otel")
    if traces_exporter is None:
        monkeypatch.delenv("OTEL_TRACES_EXPORTER", raising=False)
    else:
        monkeypatch.setenv("OTEL_TRACES_EXPORTER", traces_exporter)
    for name, value in protocol_settings.items():
        monkeypatch.setenv(name, value)

    config = AgentConfig()

    assert config.trace_otlp_export_enabled is True

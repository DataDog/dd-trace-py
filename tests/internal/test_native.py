import json
from unittest.mock import Mock
from unittest.mock import call

import pytest

from ddtrace.internal import telemetry
from ddtrace.internal.native._native import resolve_startup_config
from ddtrace.internal.settings import _config
from ddtrace.internal.settings import _core
from ddtrace.internal.settings import _startup
from ddtrace.internal.settings._config import Config


@pytest.fixture
def no_stable_config(monkeypatch):
    monkeypatch.setattr(_core, "LOCAL_CONFIG", {})
    monkeypatch.setattr(_core, "FLEET_CONFIG", {})


def _set_startup_default(monkeypatch, name, value):
    manifest = json.loads(_startup.STARTUP_CONFIG_MANIFEST)
    manifest["supportedConfigurations"][name][0]["default"] = value
    monkeypatch.setattr(_startup, "STARTUP_CONFIG_MANIFEST", json.dumps(manifest))


@pytest.mark.parametrize("report_sources", [False, True])
def test_core_config_resolves_programmatic_values_with_source_ids(report_sources):
    name = "DD_TRACE_STATS_COMPUTATION_ENABLED"
    settings, sources = resolve_startup_config(
        _startup.STARTUP_CONFIG_MANIFEST,
        [
            ("env_var", [(name, False, None)]),
            ("fleet_stable_config", [(name, True, "fleet-policy")]),
            ("code", [("stats", False, None)]),
        ],
        report_sources,
    )

    assert settings["_trace_compute_stats"] == (False, "code")
    if report_sources:
        assert sources[name] == [
            (True, "default", None),
            (False, "env_var", None),
            (True, "fleet_stable_config", "fleet-policy"),
            (False, "code", None),
        ]
    else:
        assert sources == {}


@pytest.mark.parametrize(("dd_service", "expected"), [(None, "otel-service"), ("dd-service", "dd-service")])
@pytest.mark.usefixtures("no_stable_config")
def test_core_config_uses_the_otel_service_mapping_when_set(monkeypatch, dd_service, expected):
    if dd_service is None:
        monkeypatch.delenv("DD_SERVICE", raising=False)
    else:
        monkeypatch.setenv("DD_SERVICE", dd_service)
    monkeypatch.setenv("OTEL_SERVICE_NAME", "otel-service")

    assert Config().service == expected


@pytest.mark.parametrize("buffer_size", ["1_024", str(1 << 80)])
def test_core_config_loads_one_tracer_startup_snapshot(monkeypatch, buffer_size):
    resolve = Mock(wraps=resolve_startup_config)
    report = Mock()
    monkeypatch.setattr(_startup._native, "resolve_startup_config", resolve)
    monkeypatch.setattr(telemetry, "telemetry_enabled", True)
    monkeypatch.setattr(telemetry.telemetry_writer, "add_configuration", report)
    monkeypatch.setattr(_core, "LOCAL_CONFIG", {"DD_ENV": "local", "DD_TRACE_STARTUP_LOGS": "true"})
    monkeypatch.setattr(_core, "FLEET_CONFIG", {"DD_ENV": "fleet", "DD_REMOTECONFIG_POLL_SECONDS": "7.5"})
    monkeypatch.setattr(_core, "FLEET_CONFIG_IDS", {"DD_ENV": "fleet-id", "DD_REMOTECONFIG_POLL_SECONDS": "poll-id"})
    monkeypatch.setenv("DD_APP_KEY", "startup-test-key")
    monkeypatch.delenv("DD_REMOTE_CONFIG_POLL_INTERVAL_SECONDS", raising=False)
    monkeypatch.setenv("DD_REMOTECONFIG_POLL_SECONDS", "6")
    _set_startup_default(monkeypatch, "DD_TRACE_STARTUP_LOGS", "false")
    monkeypatch.setenv("DD_ENV", "process")
    monkeypatch.setenv("DD_SERVICE", "service")
    monkeypatch.setenv("DD_VERSION", "version")
    monkeypatch.setenv("DD_TRACE_STARTUP_LOGS", " TRUE")
    monkeypatch.setenv("DD_TRACE_WRITER_BUFFER_SIZE_BYTES", buffer_size)
    monkeypatch.delenv("OTEL_SERVICE_NAME", raising=False)

    config = Config()

    resolve.assert_called_once()
    _, layers, report_sources = resolve.call_args.args
    assert report_sources is True
    assert ("DD_REMOTECONFIG_POLL_SECONDS", 6.0, None) in dict(layers)["env_var"]
    assert config.env == "fleet"
    assert config.service == "service"
    assert config.version == "version"
    assert config._startup_logs_enabled is False
    assert config._trace_writer_buffer_size == int(buffer_size)
    assert config._remote_config_poll_interval == 7.5
    assert config._dd_app_key == "startup-test-key"
    assert all(entry.args[0] != "DD_APP_KEY" for entry in report.call_args_list)
    assert [entry for entry in report.call_args_list if entry.args[0] == "DD_ENV"] == [
        call("DD_ENV", None, "default"),
        call("DD_ENV", "local", "local_stable_config"),
        call("DD_ENV", "process", "env_var"),
        call("DD_ENV", "fleet", "fleet_stable_config", "fleet-id"),
    ]
    assert [entry for entry in report.call_args_list if entry.args[0] == "DD_TRACE_STARTUP_LOGS"] == [
        call("DD_TRACE_STARTUP_LOGS", False, "default"),
        call("DD_TRACE_STARTUP_LOGS", True, "local_stable_config"),
        call("DD_TRACE_STARTUP_LOGS", False, "env_var"),
    ]
    assert [entry for entry in report.call_args_list if entry.args[0] == "DD_REMOTE_CONFIG_POLL_INTERVAL_SECONDS"] == [
        call("DD_REMOTE_CONFIG_POLL_INTERVAL_SECONDS", 5.0, "default"),
        call("DD_REMOTE_CONFIG_POLL_INTERVAL_SECONDS", 6.0, "env_var"),
        call("DD_REMOTE_CONFIG_POLL_INTERVAL_SECONDS", 7.5, "fleet_stable_config", "poll-id"),
    ]


def test_core_config_keeps_numeric_conversion_errors_in_source_order(monkeypatch):
    name = "DD_TRACE_WRITER_BUFFER_SIZE_BYTES"
    monkeypatch.setattr(_core, "LOCAL_CONFIG", {name: "local-invalid"})
    monkeypatch.setenv(name, "env-invalid")
    monkeypatch.setattr(_core, "FLEET_CONFIG", {name: "1024"})

    with pytest.raises(ValueError, match="'local-invalid'"):
        Config()


@pytest.mark.parametrize("number", ["NaN", "inf", "-inf"])
@pytest.mark.usefixtures("no_stable_config")
def test_core_config_preserves_nonfinite_python_values(monkeypatch, number):
    resolve = Mock(wraps=resolve_startup_config)
    monkeypatch.setattr(_startup._native, "resolve_startup_config", resolve)
    name = "DD_REMOTE_CONFIG_POLL_INTERVAL_SECONDS"
    monkeypatch.setenv(name, number)

    assert str(Config()._remote_config_poll_interval) == str(float(number))
    resolve.assert_called_once()
    env_entries = dict(resolve.call_args.args[1]).get("env_var", [])
    assert [value for key, value, _ in env_entries if key == name] == ([] if number == "NaN" else [float(number)])


@pytest.mark.parametrize(("env_limit", "warns"), [(None, False), ("101", False), ("102", True)])
@pytest.mark.usefixtures("no_stable_config")
def test_core_config_rate_limit_warning_uses_manifest_default(monkeypatch, env_limit, warns):
    name = "DD_TRACE_RATE_LIMIT"
    _set_startup_default(monkeypatch, name, "101")
    monkeypatch.setitem(_startup.STARTUP_CONFIGURATIONS, "_trace_rate_limit", (name, "int", 101))
    monkeypatch.delenv("DD_TRACE_SAMPLING_RULES", raising=False)
    if env_limit is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, env_limit)

    warning = Mock()
    monkeypatch.setattr(_config.log, "warning", warning)
    assert Config()._trace_rate_limit == (101 if env_limit is None else int(env_limit))
    assert any(entry.args[0].startswith("DD_TRACE_RATE_LIMIT is set") for entry in warning.call_args_list) is warns


@pytest.mark.parametrize(("raw_default", "expected"), [("61.0", 61), ("61.25", 61.25)])
@pytest.mark.usefixtures("no_stable_config")
def test_core_config_heartbeat_uses_manifest_default(monkeypatch, raw_default, expected):
    name = "DD_TELEMETRY_HEARTBEAT_INTERVAL"
    _set_startup_default(monkeypatch, name, raw_default)
    monkeypatch.setitem(
        _startup.STARTUP_CONFIGURATIONS, "_telemetry_heartbeat_interval", (name, "decimal", float(raw_default))
    )
    monkeypatch.delenv(name, raising=False)

    heartbeat = Config()._telemetry_heartbeat_interval
    assert heartbeat == expected
    assert type(heartbeat) is type(expected)


@pytest.mark.usefixtures("no_stable_config")
def test_core_config_accepts_environment_strings_with_surrogate_escapes(monkeypatch):
    monkeypatch.setenv("DD_ENV", "stage-\udcff")

    assert Config().env == "stage-\udcff"


@pytest.mark.parametrize(
    "property_name,raw_default,expected",
    [
        ("_startup_logs_enabled", "false", False),
        ("_trace_api", "v0.4", "v0.4"),
        ("_ci_visibility_agentless_url", "https://example.com", "https://example.com"),
        ("_inject_force", "true", True),
    ],
)
@pytest.mark.usefixtures("no_stable_config")
def test_core_config_uses_the_compiled_manifest_default(monkeypatch, property_name, raw_default, expected):
    name, _, _ = _startup.STARTUP_CONFIGURATIONS[property_name]
    resolve = Mock(wraps=resolve_startup_config)
    monkeypatch.setattr(_startup._native, "resolve_startup_config", resolve)
    monkeypatch.setattr(telemetry, "telemetry_enabled", False)
    monkeypatch.delenv(name, raising=False)
    _set_startup_default(monkeypatch, name, raw_default)

    assert getattr(Config(), property_name) == expected
    resolve.assert_called_once()
    assert resolve.call_args.args[2] is False


@pytest.mark.usefixtures("no_stable_config")
def test_core_config_uses_host_values_when_the_native_schema_is_unavailable(monkeypatch):
    monkeypatch.setattr(_startup, "STARTUP_CONFIG_MANIFEST", "invalid")
    monkeypatch.delenv("DD_TRACE_STARTUP_LOGS", raising=False)
    monkeypatch.setenv("DD_TRACE_WRITER_BUFFER_SIZE_BYTES", "1_024")

    config = Config()

    assert config._startup_logs_enabled is True
    assert config._trace_writer_buffer_size == 1024

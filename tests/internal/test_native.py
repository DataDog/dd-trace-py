import json
from unittest.mock import Mock
from unittest.mock import call

import pytest

from ddtrace import tracer
from ddtrace.internal import telemetry
from ddtrace.internal.native._native import StartupConfigSchema
from ddtrace.internal.settings import _config
from ddtrace.internal.settings import _core
from ddtrace.internal.settings import _startup
from ddtrace.internal.settings._config import Config


@pytest.fixture
def no_stable_config(monkeypatch):
    monkeypatch.setattr(_core, "LOCAL_CONFIG", {})
    monkeypatch.setattr(_core, "FLEET_CONFIG", {})


@pytest.fixture
def startup_schemas(monkeypatch):
    schemas = []

    def observe_schema(manifest):
        schema = Mock(wraps=StartupConfigSchema(manifest))
        schemas.append(schema)
        return schema

    monkeypatch.setattr(_startup._native, "StartupConfigSchema", observe_schema)
    return schemas


@pytest.mark.usefixtures("no_stable_config")
def test_core_config_defers_schema_until_a_code_input(monkeypatch, startup_schemas):
    for canonical, _, _ in _startup.STARTUP_CONFIGURATIONS.values():
        monkeypatch.delenv(canonical, raising=False)
        for alias in _startup.CONFIGURATION_ALIASES.get(canonical, ()):
            monkeypatch.delenv(alias, raising=False)

    config = Config()

    assert startup_schemas == []
    assert config._configure_trace_stats(False) is False
    assert config._configure_trace_stats(True) is True
    (schema,) = startup_schemas
    assert schema.resolve.call_count == 2


def _set_startup_default(monkeypatch, name, value):
    manifest = json.loads(_startup.STARTUP_CONFIG_MANIFEST)
    manifest["supportedConfigurations"][name][0]["default"] = value
    monkeypatch.setattr(_startup, "STARTUP_CONFIG_MANIFEST", json.dumps(manifest))


@pytest.mark.parametrize("report_sources", [False, True])
def test_core_config_resolves_programmatic_values_with_source_ids(report_sources):
    name = "DD_TRACE_STATS_COMPUTATION_ENABLED"
    schema = StartupConfigSchema(_startup.STARTUP_CONFIG_MANIFEST)
    settings, sources = schema.resolve(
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

    assert schema.resolve([("code", [("stats", True, None)])], False, skip_defaults=True) == (
        {"_trace_compute_stats": (True, "code")},
        {},
    )


@pytest.mark.parametrize("schema_mode", ["compiled", "host-fallback", "restricted", "surrogate-escape"])
@pytest.mark.usefixtures("no_stable_config")
def test_core_config_reports_programmatic_trace_stats_updates(monkeypatch, startup_schemas, schema_mode):
    name = "DD_TRACE_STATS_COMPUTATION_ENABLED"
    monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("DD_TRACE_COMPUTE_STATS", raising=False)
    rejects_false = schema_mode == "restricted"
    if schema_mode == "host-fallback":
        monkeypatch.setattr(_startup, "STARTUP_CONFIG_MANIFEST", "invalid")
    elif schema_mode == "surrogate-escape":
        monkeypatch.setenv("DD_ENV", "stage-\udcff")
    elif rejects_false:
        manifest = json.loads(_startup.STARTUP_CONFIG_MANIFEST)
        manifest["supportedConfigurations"][name][0]["allowed"] = "true"
        monkeypatch.setattr(_startup, "STARTUP_CONFIG_MANIFEST", json.dumps(manifest))

    report = Mock()
    monkeypatch.setattr(telemetry.telemetry_writer, "add_configuration", report)
    config = Config()
    report.reset_mock()
    if schema_mode == "surrogate-escape":
        assert config.env == "stage-\udcff"
    recreate = Mock()
    monkeypatch.setattr("ddtrace._trace.tracer.config", config)
    monkeypatch.setattr(tracer, "_recreate", recreate)
    monkeypatch.setattr(tracer, "enabled", tracer.enabled)
    monkeypatch.setattr(telemetry, "telemetry_enabled", True)

    tracer.configure()
    for enabled in (False, True):
        tracer.configure(compute_stats_enabled=enabled)
        if rejects_false and not enabled:
            assert config._trace_compute_stats is True
            recreate.assert_not_called()
        else:
            assert config._trace_compute_stats is enabled
            assert recreate.call_args.args[1] is enabled

    stats_reports = [entry for entry in report.call_args_list if entry.args[0] == name]
    if schema_mode != "host-fallback":
        (schema,) = startup_schemas
        assert schema.resolve.call_args_list[-2:] == [
            call([("code", [("stats", False, None)])], False, skip_defaults=True),
            call([("code", [("stats", True, None)])], False, skip_defaults=True),
        ]
        accepted = (True,) if rejects_false else (False, True)
        assert stats_reports == [call(name, enabled, "code") for enabled in accepted]
    else:
        assert startup_schemas == []
        assert stats_reports == []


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
def test_core_config_loads_one_tracer_startup_snapshot(monkeypatch, startup_schemas, buffer_size):
    report = Mock()
    monkeypatch.setattr(telemetry, "telemetry_enabled", True)
    monkeypatch.setattr(telemetry.telemetry_writer, "add_configuration", report)
    monkeypatch.setattr(_core, "LOCAL_CONFIG", {"DD_ENV": "local", "DD_TRACE_STARTUP_LOGS": "true"})
    monkeypatch.setattr(_core, "FLEET_CONFIG", {"DD_ENV": "fleet", "DD_REMOTECONFIG_POLL_SECONDS": "7.5"})
    monkeypatch.setattr(_core, "FLEET_CONFIG_IDS", {"DD_ENV": "fleet-id", "DD_REMOTECONFIG_POLL_SECONDS": "poll-id"})
    monkeypatch.setenv("DD_APP_KEY", "startup-test-key")
    monkeypatch.delenv("DD_REMOTE_CONFIG_POLL_INTERVAL_SECONDS", raising=False)
    monkeypatch.setenv("DD_REMOTECONFIG_POLL_SECONDS", "6")
    _set_startup_default(monkeypatch, "DD_TRACE_STARTUP_LOGS", "false")
    monkeypatch.setitem(
        _startup.STARTUP_CONFIGURATIONS, "_startup_logs_enabled", ("DD_TRACE_STARTUP_LOGS", "boolean", False)
    )
    monkeypatch.setenv("DD_ENV", "process")
    monkeypatch.setenv("DD_SERVICE", "service")
    monkeypatch.setenv("DD_VERSION", "version")
    monkeypatch.setenv("DD_TRACE_STARTUP_LOGS", " TRUE")
    monkeypatch.setenv("DD_TRACE_WRITER_BUFFER_SIZE_BYTES", buffer_size)
    monkeypatch.delenv("OTEL_SERVICE_NAME", raising=False)

    config = Config()

    (schema,) = startup_schemas
    schema.resolve.assert_called_once()
    layers, report_sources = schema.resolve.call_args.args
    assert report_sources is True
    assert schema.resolve.call_args.kwargs == {"skip_defaults": True}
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


def test_core_config_resolves_raw_values_before_python_parsing(monkeypatch, startup_schemas):
    mapping = "DD_SERVICE_MAPPING"
    extract = "DD_TRACE_PROPAGATION_STYLE_EXTRACT"
    inject = "DD_TRACE_PROPAGATION_STYLE_INJECT"
    shared = "DD_TRACE_PROPAGATION_STYLE"
    report = Mock()
    warning = Mock()
    monkeypatch.setattr(telemetry, "telemetry_enabled", True)
    monkeypatch.setattr(telemetry.telemetry_writer, "add_configuration", report)
    monkeypatch.setattr(_config.log, "warning", warning)
    monkeypatch.delenv("OTEL_PROPAGATORS", raising=False)
    monkeypatch.delenv("DD_TRACE_PROPAGATION_BEHAVIOR_EXTRACT", raising=False)
    monkeypatch.delenv(extract, raising=False)
    monkeypatch.setenv(shared, " b3 ")
    monkeypatch.setenv(inject, "datadog")
    monkeypatch.setenv(mapping, "api:env")
    monkeypatch.setattr(_core, "LOCAL_CONFIG", {shared: "unknown-local-style", mapping: "api:local"})
    monkeypatch.setattr(_core, "FLEET_CONFIG", {shared: " TrAcEcOnTeXt ", inject: "", mapping: "key-only,api:frontend"})
    monkeypatch.setattr(
        _core, "FLEET_CONFIG_IDS", {shared: "fleet-style", inject: "fleet-inject", mapping: "fleet-map"}
    )

    config = Config()

    assert config.service_mapping == {"key-only": "", "api": "frontend"}
    assert config._propagation_style_extract == ["tracecontext"]
    assert config._propagation_style_inject == []
    assert not any(entry.args[0].startswith("Unknown DD_TRACE_PROPAGATION_STYLE") for entry in warning.call_args_list)
    (schema,) = startup_schemas
    schema.resolve.assert_called_once()
    layers = dict(schema.resolve.call_args.args[0])
    assert (extract, "unknown-local-style", None) in layers["local_stable_config"]
    assert (inject, "unknown-local-style", None) in layers["local_stable_config"]
    assert (extract, " b3 ", None) in layers["env_var"]
    assert (inject, "datadog", None) in layers["env_var"]
    assert (extract, " TrAcEcOnTeXt ", "fleet-style") in layers["fleet_stable_config"]
    assert (inject, "", "fleet-inject") in layers["fleet_stable_config"]
    assert (mapping, "key-only,api:frontend", "fleet-map") in layers["fleet_stable_config"]
    assert [entry for entry in report.call_args_list if entry.args[0] == extract] == [
        call(extract, "datadog,tracecontext,baggage", "default"),
        call(extract, "unknown-local-style", "local_stable_config"),
        call(extract, " b3 ", "env_var"),
        call(extract, " TrAcEcOnTeXt ", "fleet_stable_config", "fleet-style"),
    ]
    assert [entry for entry in report.call_args_list if entry.args[0] == inject] == [
        call(inject, "datadog,tracecontext,baggage", "default"),
        call(inject, "unknown-local-style", "local_stable_config"),
        call(inject, "datadog", "env_var"),
        call(inject, "", "fleet_stable_config", "fleet-inject"),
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
def test_core_config_preserves_nonfinite_python_values(monkeypatch, startup_schemas, number):
    name = "DD_REMOTE_CONFIG_POLL_INTERVAL_SECONDS"
    monkeypatch.setenv(name, number)
    monkeypatch.setenv("DD_ENV", "test")

    assert str(Config()._remote_config_poll_interval) == str(float(number))
    (schema,) = startup_schemas
    schema.resolve.assert_called_once()
    env_entries = dict(schema.resolve.call_args.args[0]).get("env_var", [])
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


def test_core_config_generated_defaults_match_the_compiled_manifest():
    schema = StartupConfigSchema(_startup.STARTUP_CONFIG_MANIFEST)
    settings, sources = schema.resolve([], True)
    for property_name, (name, _, default) in _startup.STARTUP_CONFIGURATIONS.items():
        resolved = settings[property_name]
        if default is None:
            assert resolved is None
            assert name not in sources
        else:
            assert resolved == (default, "default")
            assert type(resolved[0]) is type(default)
            assert sources[name] == [(default, "default", None)]


@pytest.mark.parametrize(
    "name,property_name,default,raw,expected",
    [
        ("DD_TRACE_API_VERSION", "_trace_api", None, "v0.4", "v0.4"),
        (
            "DD_CIVISIBILITY_AGENTLESS_URL",
            "_ci_visibility_agentless_url",
            "",
            "https://example.com",
            "https://example.com",
        ),
        ("DD_INJECT_FORCE", "_inject_force", None, "true", True),
    ],
)
@pytest.mark.usefixtures("no_stable_config")
def test_core_config_keeps_python_unset_defaults(monkeypatch, name, property_name, default, raw, expected):
    monkeypatch.delenv(name, raising=False)
    assert getattr(Config(), property_name) == default

    monkeypatch.setenv(name, raw)
    assert getattr(Config(), property_name) == expected


@pytest.mark.usefixtures("no_stable_config")
def test_core_config_uses_host_values_when_the_native_schema_is_unavailable(monkeypatch):
    monkeypatch.setattr(_startup, "STARTUP_CONFIG_MANIFEST", "invalid")
    monkeypatch.delenv("DD_TRACE_STARTUP_LOGS", raising=False)
    monkeypatch.setenv("DD_TRACE_WRITER_BUFFER_SIZE_BYTES", "1_024")

    config = Config()

    assert config._startup_logs_enabled is True
    assert config._trace_writer_buffer_size == 1024

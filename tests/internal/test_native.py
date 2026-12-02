import json
from unittest.mock import Mock
from unittest.mock import call

import pytest

from ddtrace import tracer
from ddtrace.internal import telemetry
from ddtrace.internal.native import _native
from ddtrace.internal.native._native import StartupConfigSchema
from ddtrace.internal.settings import _config
from ddtrace.internal.settings import _core
from ddtrace.internal.settings import _startup
from ddtrace.internal.settings._config import Config
from ddtrace.internal.utils.formats import parse_tags_str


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


@pytest.mark.parametrize(
    "value, expected",
    [
        ("1", True),
        ("TrUe", True),
        ("YeS", True),
        ("On", True),
        (" on", False),
        ("yes\t", False),
        ("0", False),
        ("FALSE", False),
        ("off", False),
        ("", False),
        ("yes\udcff", False),
    ],
)
def test_envier_boolean_parser(value, expected):
    assert _native.parse_envier_bool(value) is expected


@pytest.mark.usefixtures("no_stable_config")
def test_appsec_and_iast_use_native_boolean_parser(monkeypatch):
    from ddtrace.internal.settings import asm

    monkeypatch.setattr(asm.ASMConfig, "_asm_libddwaf_available", True)
    monkeypatch.setattr(asm.ASMConfig, "_iast_supported", True)
    monkeypatch.setattr(asm, "in_aws_lambda", lambda: False)
    monkeypatch.setenv("DD_APPSEC_ENABLED", "YeS")
    monkeypatch.setenv("DD_IAST_ENABLED", "On")
    assert asm.ASMConfig._asm_enabled.parser is _native.parse_envier_bool
    assert asm.ASMConfig._iast_enabled.parser is _native.parse_envier_bool

    config = asm.ASMConfig()
    assert config._asm_enabled is True
    assert config._iast_enabled is True
    assert config.parsed._asm_enabled is True
    assert config.value_source("DD_APPSEC_ENABLED") == "env_var"

    monkeypatch.setattr(_core, "FLEET_CONFIG", {"DD_APPSEC_ENABLED": "off"})
    monkeypatch.setattr(_core, "FLEET_CONFIG_IDS", {"DD_APPSEC_ENABLED": "security-policy"})
    monkeypatch.setenv("DD_IAST_ENABLED", " on")
    config.reset()
    assert config._asm_enabled is False
    assert config._iast_enabled is False
    assert config.parsed._asm_enabled is False
    assert config.value_source("DD_APPSEC_ENABLED") == "fleet_stable_config"
    assert config.config_id("DD_APPSEC_ENABLED") == "security-policy"


@pytest.mark.usefixtures("no_stable_config")
@pytest.mark.parametrize("poll_interval", [None, "NaN"])
def test_core_config_defers_schema_until_a_code_input(monkeypatch, startup_schemas, poll_interval):
    for canonical, _, _ in _startup.STARTUP_CONFIGURATIONS.values():
        monkeypatch.delenv(canonical, raising=False)
        for alias in _startup.CONFIGURATION_ALIASES.get(canonical, ()):
            monkeypatch.delenv(alias, raising=False)
    if poll_interval is not None:
        monkeypatch.setenv("DD_REMOTE_CONFIG_POLL_INTERVAL_SECONDS", poll_interval)

    config = Config()

    if poll_interval is not None:
        assert str(config._remote_config_poll_interval) == "nan"
    assert startup_schemas == []
    assert config._configure_trace_stats(False) is False
    assert config._configure_trace_stats(True) is True
    (schema,) = startup_schemas
    assert schema.resolve.call_count == 2


@pytest.mark.usefixtures("no_stable_config")
def test_core_config_passes_raw_scalars_for_native_parsing(monkeypatch, startup_schemas):
    inputs = {
        "DD_TRACE_STARTUP_LOGS": " TRUE ",
        "DD_TRACE_RATE_LIMIT": " \t+1_024 ",
        "DD_REMOTE_CONFIG_POLL_INTERVAL_SECONDS": " 1_2.5 ",
    }
    for name, raw in inputs.items():
        monkeypatch.setenv(name, raw)

    config = Config()
    assert config._startup_logs_enabled is False
    assert config._trace_rate_limit == 1024
    assert config._remote_config_poll_interval == 12.5

    (schema,) = startup_schemas
    entries = dict(schema.resolve.call_args.args[0])["env_var"]
    assert {name: value for name, value, _ in entries if name in inputs} == inputs


@pytest.mark.parametrize("exporter, enabled", [("otlp", True), ("none", False)])
def test_core_config_batches_metrics_and_trace_id_settings(monkeypatch, startup_schemas, exporter, enabled):
    runtime_metrics = "DD_RUNTIME_METRICS_ENABLED"
    otel_metrics = "DD_METRICS_OTEL_ENABLED"
    trace_id = "DD_TRACE_128_BIT_TRACEID_GENERATION_ENABLED"
    tag_limit = "DD_TRACE_X_DATADOG_TAGS_MAX_LENGTH"
    monkeypatch.setattr(_core, "LOCAL_CONFIG", {runtime_metrics: "false"})
    monkeypatch.setattr(_core, "FLEET_CONFIG", {trace_id: "false", tag_limit: "-1"})
    monkeypatch.setattr(_core, "FLEET_CONFIG_IDS", {trace_id: "trace-id", tag_limit: "tag-limit"})
    monkeypatch.setenv(runtime_metrics, "true")
    monkeypatch.setenv(otel_metrics, "true")
    monkeypatch.setenv(tag_limit, "512")
    monkeypatch.setenv("OTEL_METRICS_EXPORTER", exporter)
    monkeypatch.delenv("OTEL_SDK_DISABLED", raising=False)
    monkeypatch.delenv(trace_id, raising=False)
    set_trace_id = Mock()
    monkeypatch.setattr(_config._native_config, "set_128_bit_trace_id_enabled", set_trace_id)
    report = Mock()
    monkeypatch.setattr(telemetry, "telemetry_enabled", True)
    monkeypatch.setattr(telemetry.telemetry_writer, "add_configuration", report)

    config = Config()

    assert config._runtime_metrics_enabled is enabled
    assert config._otel_metrics_enabled is enabled
    set_trace_id.assert_called_once_with(False)
    assert config._x_datadog_tags_max_length == 0
    assert not config._x_datadog_tags_enabled
    assert report.call_args_list.count(call("OTEL_METRICS_EXPORTER", exporter, "env_var")) == 1
    assert [entry for entry in report.call_args_list if entry.args[0] == tag_limit] == [
        call(tag_limit, 512, "default"),
        call(tag_limit, 512, "env_var"),
        call(tag_limit, -1, "fleet_stable_config", "tag-limit"),
    ]

    (schema,) = startup_schemas
    schema.resolve.assert_called_once()
    layers = dict(schema.resolve.call_args.args[0])
    assert (runtime_metrics, "false", None) in layers.get("local_stable_config", ())
    assert (runtime_metrics, "true", None) in layers["env_var"]
    assert (otel_metrics, "true", None) in layers["env_var"]
    assert (trace_id, "false", "trace-id") in layers["fleet_stable_config"]
    assert (tag_limit, "-1", "tag-limit") in layers["fleet_stable_config"]


def test_core_config_batches_stats_cardinality_limits(monkeypatch, startup_schemas):
    total = "DD_TRACE_STATS_CARDINALITY_LIMIT"
    endpoint = "DD_TRACE_STATS_HTTP_ENDPOINT_CARDINALITY_LIMIT"
    peer = "DD_TRACE_STATS_PEER_TAGS_CARDINALITY_LIMIT"
    resource = "DD_TRACE_STATS_RESOURCE_CARDINALITY_LIMIT"
    additional = "DD_TRACE_STATS_ADDITIONAL_TAGS_CARDINALITY_LIMIT"
    for name in (total, endpoint, peer, resource, additional):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(_core, "LOCAL_CONFIG", {total: "500", endpoint: "256"})
    monkeypatch.setattr(_core, "FLEET_CONFIG", {total: "1_000", peer: "0"})
    monkeypatch.setattr(_core, "FLEET_CONFIG_IDS", {total: "total-policy", peer: "peer-policy"})
    monkeypatch.setenv(resource, " +1_200 ")
    monkeypatch.setenv(additional, "25")
    report = Mock()
    monkeypatch.setattr(telemetry, "telemetry_enabled", True)
    monkeypatch.setattr(telemetry.telemetry_writer, "add_configuration", report)

    config = Config()

    assert config._trace_stats_cardinality_limits == {
        "whole_key_limit": 1000,
        "resource_limit": 1200,
        "http_endpoint_limit": 256,
        "peer_tags_limit": 512,
        "additional_tags_limit": 25,
    }
    assert [entry for entry in report.call_args_list if entry.args[0] == total] == [
        call(total, 7000, "default"),
        call(total, 500, "local_stable_config"),
        call(total, 1000, "fleet_stable_config", "total-policy"),
    ]
    (schema,) = startup_schemas
    schema.resolve.assert_called_once()
    layers = dict(schema.resolve.call_args.args[0])
    assert (total, "500", None) in layers["local_stable_config"]
    assert (endpoint, "256", None) in layers["local_stable_config"]
    assert (resource, " +1_200 ", None) in layers["env_var"]
    assert (additional, "25", None) in layers["env_var"]
    assert (total, "1_000", "total-policy") in layers["fleet_stable_config"]
    assert (peer, "0", "peer-policy") in layers["fleet_stable_config"]


@pytest.mark.usefixtures("no_stable_config")
@pytest.mark.parametrize("raw, expected", [("9223372036854775808", 2**63), ("１２", 12)])
def test_core_config_preserves_python_only_integers(monkeypatch, raw, expected):
    monkeypatch.setenv("DD_TRACE_RATE_LIMIT", raw)
    assert Config()._trace_rate_limit == expected


@pytest.mark.usefixtures("no_stable_config")
def test_core_config_preserves_an_integer_error_from_an_overridden_source(monkeypatch):
    monkeypatch.setattr(_core, "LOCAL_CONFIG", {"DD_TRACE_RATE_LIMIT": "1__2"})
    monkeypatch.setenv("DD_TRACE_RATE_LIMIT", "12")

    with pytest.raises(ValueError, match="invalid literal for int"):
        Config()


@pytest.mark.parametrize("report_sources", [False, True])
def test_core_config_resolves_programmatic_values_with_source_ids(report_sources):
    name = "DD_TRACE_STATS_COMPUTATION_ENABLED"
    schema = StartupConfigSchema(_startup.STARTUP_CONFIG_MANIFEST)
    settings, sources, rejected = schema.resolve(
        [
            ("env_var", [(name, False, None)]),
            ("fleet_stable_config", [(name, True, "fleet-policy")]),
            ("code", [("stats", False, None)]),
        ],
        report_sources,
    )

    assert settings["_trace_compute_stats"] == (False, "code")
    assert not rejected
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
        set(),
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
    for schema in startup_schemas:
        schema.resolve.reset_mock()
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
        assert schema.resolve.call_args_list == [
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
    assert schema.resolve.call_args.kwargs == {
        "skip_defaults": True,
        "raw_source_names": (
            "DD_SERVICE_MAPPING",
            "DD_TRACE_PROPAGATION_STYLE_EXTRACT",
            "DD_TRACE_PROPAGATION_STYLE_INJECT",
        ),
    }
    assert ("DD_REMOTE_CONFIG_POLL_INTERVAL_SECONDS", "6", None) in dict(layers)["env_var"]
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


def test_core_config_resolves_service_mapping_and_propagation_styles(monkeypatch, startup_schemas):
    mapping = "DD_SERVICE_MAPPING"
    extract = "DD_TRACE_PROPAGATION_STYLE_EXTRACT"
    inject = "DD_TRACE_PROPAGATION_STYLE_INJECT"
    shared = "DD_TRACE_PROPAGATION_STYLE"
    fleet_styles = "\u001cTrAcEcOnTeXt\u0085, ,NoNe"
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
    monkeypatch.setattr(_core, "FLEET_CONFIG", {shared: fleet_styles, inject: "", mapping: "key-only,api:frontend"})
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
    assert (extract, fleet_styles, "fleet-style") in layers["fleet_stable_config"]
    assert (inject, "", "fleet-inject") in layers["fleet_stable_config"]
    assert (mapping, "key-only,api:frontend", "fleet-map") in layers["fleet_stable_config"]
    assert [entry for entry in report.call_args_list if entry.args[0] == extract] == [
        call(extract, "datadog,tracecontext,baggage", "default"),
        call(extract, "unknown-local-style", "local_stable_config"),
        call(extract, " b3 ", "env_var"),
        call(extract, fleet_styles, "fleet_stable_config", "fleet-style"),
    ]
    assert [entry for entry in report.call_args_list if entry.args[0] == inject] == [
        call(inject, "datadog,tracecontext,baggage", "default"),
        call(inject, "unknown-local-style", "local_stable_config"),
        call(inject, "datadog", "env_var"),
        call(inject, "", "fleet_stable_config", "fleet-inject"),
    ]
    assert [entry for entry in report.call_args_list if entry.args[0] == mapping] == [
        call(mapping, "", "default"),
        call(mapping, "api:local", "local_stable_config"),
        call(mapping, "api:env", "env_var"),
        call(mapping, "key-only,api:frontend", "fleet_stable_config", "fleet-map"),
    ]


def test_core_config_parses_propagation_arrays_before_python_filters_styles():
    schema = _startup.StartupConfig.compile_schema()
    extract = "DD_TRACE_PROPAGATION_STYLE_EXTRACT"
    inject = "DD_TRACE_PROPAGATION_STYLE_INJECT"
    raw = "\u001cTrAcEcOnTeXt\u0085, \ufeffb3, ,none"

    settings, sources, rejected = schema.resolve(
        [("fleet_stable_config", [(extract, raw, "propagation-id"), (inject, "", "empty-id")])],
        True,
        skip_defaults=True,
        raw_source_names=(extract, inject),
    )

    assert not rejected
    assert settings == {
        "_propagation_style_extract": (["TrAcEcOnTeXt", "\ufeffb3", "none"], "fleet_stable_config"),
        "_propagation_style_inject": ([], "fleet_stable_config"),
    }
    assert sources == {
        extract: [(raw, "fleet_stable_config", "propagation-id")],
        inject: [("", "fleet_stable_config", "empty-id")],
    }


def test_core_config_projects_parsed_and_raw_map_sources():
    schema = StartupConfigSchema(
        json.dumps(
            {
                "version": "2",
                "supportedConfigurations": {
                    "DD_TAGS": [{"type": "map", "internalPropertyName": "tags", "configurationNames": ["tags"]}],
                    "DD_SERVICE_MAPPING": [{"type": "map", "internalPropertyName": "service_mapping"}],
                },
            }
        )
    )

    settings, sources, rejected = schema.resolve(
        [
            ("env_var", [("DD_TAGS", "a:one", None)]),
            ("fleet_stable_config", [("DD_SERVICE_MAPPING", "api:server", "mapping-id")]),
            ("code", [("tags", {"b": "two"}, None)]),
        ],
        True,
        skip_defaults=True,
        raw_source_names=("DD_SERVICE_MAPPING",),
    )

    assert settings == {"tags": ({"b": "two"}, "code"), "service_mapping": ({"api": "server"}, "fleet_stable_config")}
    assert sources == {
        "DD_TAGS": [({"a": "one"}, "env_var", None), ({"b": "two"}, "code", None)],
        "DD_SERVICE_MAPPING": [("api:server", "fleet_stable_config", "mapping-id")],
    }
    assert not rejected


@pytest.mark.parametrize("host_fallback", [False, True])
def test_core_config_reads_tag_maps_in_the_startup_batch(monkeypatch, startup_schemas, host_fallback):
    monkeypatch.delenv("OTEL_RESOURCE_ATTRIBUTES", raising=False)
    monkeypatch.setenv("DD_TAGS", "a:env")
    monkeypatch.setenv("DD_TRACE_HEADER_TAGS", "header:\tresponse:tag x-custom")
    monkeypatch.setattr(_core, "LOCAL_CONFIG", {})
    monkeypatch.setattr(_core, "FLEET_CONFIG", {"DD_TAGS": "a:stable,git.commit.sha:private"})
    monkeypatch.setattr(_core, "FLEET_CONFIG_IDS", {"DD_TAGS": "tags-id"})
    report = Mock()
    monkeypatch.setattr(telemetry, "telemetry_enabled", True)
    monkeypatch.setattr(telemetry.telemetry_writer, "add_configuration", report)
    if host_fallback:
        monkeypatch.setattr(_startup, "STARTUP_CONFIG_MANIFEST", "invalid")

    config = Config()

    assert config.tags == {"a": "stable"}
    assert config._trace_http_header_tags == {"header": "response:tag", "x-custom": ""}
    assert [entry for entry in report.call_args_list if entry.args[0] == "DD_TAGS"] == [
        call("DD_TAGS", {}, "default"),
        call("DD_TAGS", {"a": "env"}, "env_var"),
        call("DD_TAGS", {"a": "stable"}, "fleet_stable_config", "tags-id"),
    ]
    if host_fallback:
        assert not startup_schemas
        return
    (schema,) = startup_schemas
    schema.resolve.assert_called_once()
    layers = dict(schema.resolve.call_args.args[0])
    assert ("DD_TAGS", "a:stable,git.commit.sha:private", "tags-id") in layers["fleet_stable_config"]
    assert ("DD_TRACE_HEADER_TAGS", "header:\tresponse:tag x-custom", None) in layers["env_var"]


def test_core_config_preserves_otel_tag_precedence(monkeypatch):
    otel_tags = "a=otel,git.commit.sha=private"
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", otel_tags)
    monkeypatch.delenv("DD_TAGS", raising=False)
    monkeypatch.setattr(_core, "LOCAL_CONFIG", {"DD_TAGS": "a:local"})
    monkeypatch.setattr(_core, "FLEET_CONFIG", {})
    report = Mock()
    monkeypatch.setattr(telemetry, "telemetry_enabled", True)
    monkeypatch.setattr(telemetry.telemetry_writer, "add_configuration", report)

    config = Config()

    assert config.tags == {"a": "otel"}
    assert [entry for entry in report.call_args_list if entry.args[0] == "DD_TAGS"] == [
        call("DD_TAGS", {}, "default"),
        call("DD_TAGS", {"a": "local"}, "local_stable_config"),
        call("DD_TAGS", otel_tags, "otel_env_var"),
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
    assert [value for key, value, _ in env_entries if key == name] == ([] if number == "NaN" else [number])


@pytest.mark.parametrize(("env_limit", "warns"), [(None, False), ("101", False), ("102", True)])
@pytest.mark.usefixtures("no_stable_config")
def test_core_config_rate_limit_warning_uses_manifest_default(monkeypatch, env_limit, warns):
    name = "DD_TRACE_RATE_LIMIT"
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
    monkeypatch.setitem(
        _startup.STARTUP_CONFIGURATIONS, "_telemetry_heartbeat_interval", (name, "decimal", float(raw_default))
    )
    monkeypatch.delenv(name, raising=False)

    heartbeat = Config()._telemetry_heartbeat_interval
    assert heartbeat == expected
    assert type(heartbeat) is type(expected)


def test_core_config_generated_defaults_match_the_compiled_manifest():
    schema = StartupConfigSchema(_startup.STARTUP_CONFIG_MANIFEST)
    settings, sources, rejected = schema.resolve([], True)
    assert not rejected
    for property_name, (name, kind, default) in _startup.STARTUP_CONFIGURATIONS.items():
        resolved = settings[property_name]
        if default is None:
            assert resolved is None
            assert name not in sources
        else:
            expected = default
            if kind == "map":
                expected = parse_tags_str(default)
            elif kind == "array":
                expected = [item for part in default.split(",") if (item := part.strip())]
            assert resolved == (expected, "default")
            assert type(resolved[0]) is type(expected)
            assert sources[name] == [(expected, "default", None)]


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

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import ddtrace._error_attribution as attribution
from ddtrace.internal.settings import appsec_telemetry
from ddtrace.internal.settings._agent import config as agent_config
from ddtrace.internal.settings.process_tags import process_tags_config
import ddtrace.internal.telemetry as telemetry
from ddtrace.internal.telemetry import inputs
from ddtrace.internal.utils.version import version as product_version
from ddtrace.version import __version__


_DDTRACE_ROOT = Path(attribution.__file__).parent


@pytest.fixture
def unresolved(monkeypatch):
    monkeypatch.setattr(inputs, "_library_provider", None)
    monkeypatch.setattr(inputs, "_provider", None)


def _candidate(name, version):
    return (
        SimpleNamespace(name=name, value="ddtrace.provider", load=lambda: pytest.fail("loaded")),
        SimpleNamespace(metadata={"Name": name, "Version": version}),
    )


def test_ddtrace_declares_its_identity(unresolved):
    assert inputs.get_library() == ("ddtrace", __version__, product_version)


def test_resolution_is_cached(unresolved, monkeypatch):
    inputs.get_library()
    assert inputs.is_library_code(str(_DDTRACE_ROOT / "x.py"))
    monkeypatch.setattr(inputs, "first_party_entry_points", lambda group: pytest.fail("looked up twice"))

    assert inputs.get_library().name == "ddtrace"
    assert inputs.is_library_code(str(_DDTRACE_ROOT / "x.py"))


def test_reading_the_identity_does_not_load_the_entry_point(unresolved, monkeypatch):
    monkeypatch.setattr(inputs, "first_party_entry_points", lambda group: [_candidate("ddtrace-serverless", "1.0.0")])

    assert inputs.get_library() == ("ddtrace-serverless", "1.0.0", "1.0.0")


@pytest.mark.parametrize("metadata", [[], [_candidate("ddtrace", None)]], ids=["no-provider", "missing-version"])
def test_unusable_provider_reports_unknown_library(unresolved, monkeypatch, metadata):
    monkeypatch.setattr(inputs, "first_party_entry_points", lambda group: metadata)

    assert inputs.get_library() == ("", "0.0.0", "0.0.0")
    assert not inputs.is_library_code(str(_DDTRACE_ROOT / "x.py"))


def test_invalid_metadata_does_not_hide_a_valid_provider(unresolved, monkeypatch):
    candidates = [_candidate("ddtrace", None), _candidate("ddtrace-serverless", "1.0.0rc1")]
    monkeypatch.setattr(inputs, "first_party_entry_points", lambda group: candidates)

    assert inputs.get_library() == ("ddtrace-serverless", "1.0.0rc1", "1.0.0-rc1")


def test_a_failing_entry_point_lookup_leaves_the_library_unknown(unresolved, monkeypatch):
    def malformed(group):
        raise TypeError("malformed entry point metadata")

    monkeypatch.setattr(inputs, "first_party_entry_points", malformed)

    assert inputs.get_library() == ("", "0.0.0", "0.0.0")
    assert not inputs.is_library_code(str(_DDTRACE_ROOT / "x.py"))


def test_an_entry_point_that_fails_to_load_attributes_nothing(unresolved, monkeypatch):
    entry_point, distribution = _candidate("ddtrace", "1.0.0")
    entry_point.load = lambda: 1 / 0
    monkeypatch.setattr(inputs, "first_party_entry_points", lambda group: [(entry_point, distribution)])

    assert not inputs.is_library_code(str(_DDTRACE_ROOT / "x.py"))
    assert inputs.get_integration(str(_DDTRACE_ROOT / "contrib/flask/patch.py")) is None


@pytest.mark.subprocess(env={"DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false"})
def test_importing_ddtrace_resolves_no_identity():
    import sys

    import ddtrace  # noqa: F401
    from ddtrace.internal.telemetry import inputs

    assert inputs._library_provider is None
    assert inputs._provider is None
    assert "ddtrace._error_attribution" not in sys.modules


@pytest.mark.subprocess(env={"DD_INSTRUMENTATION_TELEMETRY_ENABLED": "true"})
def test_enabled_telemetry_loads_the_attribution_with_its_excepthook():
    import sys

    import ddtrace
    from ddtrace.internal.telemetry import inputs
    from ddtrace.internal.utils.version import version

    assert "ddtrace._error_attribution" in sys.modules
    assert inputs.get_library() == ("ddtrace", ddtrace.__version__, version)
    assert inputs.is_library_code(ddtrace.__file__)


@pytest.mark.subprocess(
    env={"DD_INSTRUMENTATION_TELEMETRY_ENABLED": "true", "DD_TRACE_RATE_LIMIT": "not-an-int"},
    err=None,
)
def test_errors_raised_while_importing_ddtrace_are_still_attributed():
    import sys
    import traceback

    try:
        import ddtrace  # noqa: F401
    except Exception as exc:
        filename = traceback.extract_tb(exc.__traceback__)[-1].filename
    else:
        raise AssertionError("importing ddtrace should have failed")
    assert "ddtrace" not in sys.modules

    from ddtrace.internal.telemetry import inputs

    assert inputs.is_library_code(filename)


# Every package the split moves out of ddtrace/ and ddtrace depends on, as named by the package-split doc.
@pytest.mark.parametrize("package", ["_ddtrace_internal", "_ddtrace_coverage", "_ddtrace_native", "_ddtrace_testing"])
def test_attribution_resolves_owned_paths_and_excludes_lookalikes(monkeypatch, tmp_path, package):
    monkeypatch.chdir(tmp_path)
    split_root = tmp_path / "site-packages" / package
    monkeypatch.setattr(
        attribution,
        "find_spec",
        lambda name: SimpleNamespace(submodule_search_locations=[str(split_root)]) if name == package else None,
    )
    owned_file = split_root / "writer.py"

    assert attribution.is_library_code(str(_DDTRACE_ROOT / "internal/telemetry/writer.py"))
    assert attribution.is_library_code(str(owned_file))
    assert attribution.is_library_code(str(owned_file.relative_to(tmp_path)))
    assert attribution.is_library_code(owned_file.as_posix().replace("/", "\\"))
    assert not attribution.is_library_code("_ddtrace_config.py")
    assert not attribution.is_library_code(os.path.join(package, "app.py"))
    assert not attribution.is_library_code(os.path.join("ddtrace", "app.py"))


@pytest.mark.parametrize(
    "filename,expected",
    [
        ("contrib/flask/patch.py", "flask"),
        ("contrib/internal/flask/patch.py", "flask"),
        ("contrib/internal/flask/sub/mod.py", "flask"),
        ("contrib/flask/internal/mod.py", "flask"),
        ("contrib/internal/patch.py", None),
        ("contrib/patch.py", None),
        ("internal/telemetry/writer.py", None),
    ],
)
def test_ddtrace_names_the_integration_of_its_paths(filename, expected):
    path = _DDTRACE_ROOT / filename
    assert attribution.integration_of(str(path)) == expected
    assert attribution.integration_of(path.as_posix().replace("/", "\\")) == expected


def _provided(provider):
    """The library entry point, declaring provider."""
    entry_point, distribution = _candidate("ddtrace", "1.0.0")
    entry_point.load = lambda: provider
    return lambda group: [(entry_point, distribution)]


def test_ddtrace_provides_the_appsec_settings(unresolved):
    assert inputs.get_configurations() == (appsec_telemetry.config,)
    assert attribution.dependency_metadata_enabled is appsec_telemetry.dependency_metadata_enabled
    assert attribution.endpoint_collection_enabled is appsec_telemetry.endpoint_collection_enabled
    assert attribution.endpoint_collection_limit is appsec_telemetry.endpoint_collection_limit


def test_the_provider_loads_once_for_attribution_and_settings(unresolved, monkeypatch):
    loaded = []
    provider = SimpleNamespace(endpoint_collection_limit=lambda: 7)
    entry_point, distribution = _candidate("ddtrace", "1.0.0")
    entry_point.load = lambda: loaded.append(provider) or provider
    monkeypatch.setattr(inputs, "first_party_entry_points", lambda group: [(entry_point, distribution)])

    assert inputs.endpoint_collection_limit() == 7
    assert not inputs.is_library_code(str(_DDTRACE_ROOT / "x.py"))
    assert inputs.dependency_metadata_enabled() is False

    assert loaded == [provider]


def test_a_hook_the_provider_does_not_define_keeps_its_default(unresolved, monkeypatch):
    provider = SimpleNamespace(is_library_code=lambda filename: True, dependency_metadata_enabled=lambda: 1)
    monkeypatch.setattr(inputs, "first_party_entry_points", _provided(provider))

    assert inputs.is_library_code("anything.py")
    assert inputs.get_integration("anything.py") is None
    assert inputs.dependency_metadata_enabled() is True
    assert inputs.get_configurations() == ()
    assert inputs.endpoint_collection_enabled() is True
    assert inputs.endpoint_collection_limit() == inputs.DEFAULT_ENDPOINT_COLLECTION_LIMIT


@pytest.mark.parametrize(
    "lookup",
    [
        lambda group: [],
        lambda group: [_candidate("ddtrace", None)],
        _provided(SimpleNamespace()),
        lambda group: 1 / 0,
    ],
    ids=["no-provider", "invalid-metadata", "no-hooks", "failing-lookup"],
)
def test_without_the_appsec_hooks_the_defaults_apply(unresolved, monkeypatch, lookup):
    monkeypatch.setattr(inputs, "first_party_entry_points", lookup)
    defaults = appsec_telemetry.AppSecTelemetryConfig({})

    assert inputs.get_configurations() == ()
    assert inputs.dependency_metadata_enabled() is False
    assert inputs.endpoint_collection_enabled() is defaults.ENDPOINT_COLLECTION_ENABLED is True
    assert inputs.endpoint_collection_limit() == defaults.ENDPOINT_COLLECTION_LIMIT == 300


def test_a_provider_that_fails_to_load_leaves_the_defaults(unresolved, monkeypatch):
    entry_point, distribution = _candidate("ddtrace", "1.0.0")
    entry_point.load = lambda: 1 / 0
    monkeypatch.setattr(inputs, "first_party_entry_points", lambda group: [(entry_point, distribution)])

    assert inputs.get_configurations() == ()
    assert inputs.dependency_metadata_enabled() is False
    assert inputs.endpoint_collection_limit() == inputs.DEFAULT_ENDPOINT_COLLECTION_LIMIT


def test_the_appsec_settings_are_read_on_each_use(monkeypatch):
    monkeypatch.setattr(appsec_telemetry.config, "SCA_ENABLED", True)
    monkeypatch.setattr(appsec_telemetry.config, "ENDPOINT_COLLECTION_ENABLED", False)
    monkeypatch.setattr(appsec_telemetry.config, "ENDPOINT_COLLECTION_LIMIT", 42)
    assert inputs.dependency_metadata_enabled() is True
    assert inputs.endpoint_collection_enabled() is False
    assert inputs.endpoint_collection_limit() == 42

    monkeypatch.setattr(appsec_telemetry.config, "SCA_ENABLED", None)
    assert inputs.dependency_metadata_enabled() is False


def test_the_provided_configurations_are_reported_first(monkeypatch):
    reported = []
    monkeypatch.setattr(telemetry, "report_configuration", reported.append)

    telemetry._report_initial_configurations()

    assert reported == [appsec_telemetry.config, agent_config, process_tags_config]


def test_disabled_telemetry_reports_no_initial_configuration(monkeypatch):
    monkeypatch.setattr(telemetry, "telemetry_enabled", False)
    monkeypatch.setattr(telemetry, "get_configurations", lambda: pytest.fail("provider loaded"))
    reported = []
    monkeypatch.setattr(telemetry, "report_configuration", reported.append)

    telemetry._report_initial_configurations()

    assert reported == []

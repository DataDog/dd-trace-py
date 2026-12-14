from concurrent.futures import ThreadPoolExecutor
from importlib.util import module_from_spec
from importlib.util import spec_from_file_location
import logging
import os
import sys
from threading import Barrier

import pytest

from ddtrace.internal.settings._supported_configurations import CONFIGURATION_ALIASES
from ddtrace.internal.settings._supported_configurations import DEPRECATED_CONFIGURATIONS
from ddtrace.internal.settings.env import dd_environ


# settings.__init__ exports dd_environ as env, shadowing the submodule name.
env_module = sys.modules["ddtrace.internal.settings.env"]
ENV_LOGGER = env_module.__name__


def _visible_environ() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if not (key.startswith("OTEL_") and value == "")}


@pytest.fixture(autouse=True)
def reset_warned_keys():
    env_module._warned_keys.clear()
    yield
    env_module._warned_keys.clear()


def test_registered_key_no_warning(caplog):
    with caplog.at_level(logging.DEBUG, logger=ENV_LOGGER):
        dd_environ.get("DD_AGENT_HOST")
    assert caplog.text == ""


@pytest.mark.parametrize("prefix", ["DD_", "OTEL_", "_DD_", "DATADOG_"])
def test_unregistered_key_logs_once(caplog, prefix):
    key = prefix + "TOTALLY_BOGUS_XYZ"
    with caplog.at_level(logging.DEBUG, logger=ENV_LOGGER):
        dd_environ.get(key)
        dd_environ.get(key)
    assert caplog.text.count(key) == 1
    assert "Unsupported Datadog configuration variable accessed" in caplog.text


def test_non_datadog_key_skipped(caplog):
    with caplog.at_level(logging.DEBUG, logger=ENV_LOGGER):
        dd_environ.get("PATH")
        dd_environ.get("HOME")
    assert caplog.text == ""


def test_alias_is_accepted(caplog):
    _, alias = _pick_alias_pair()
    with caplog.at_level(logging.DEBUG, logger=ENV_LOGGER):
        dd_environ.get(alias)
    assert caplog.text == ""


def test_deprecated_key_logs_deprecated_message(caplog):
    if not DEPRECATED_CONFIGURATIONS:
        pytest.skip("no deprecated configurations registered")
    deprecated_key = next(iter(DEPRECATED_CONFIGURATIONS))
    with caplog.at_level(logging.DEBUG, logger=ENV_LOGGER):
        dd_environ.get(deprecated_key)
    assert "Deprecated Datadog configuration variable accessed" in caplog.text
    assert deprecated_key in caplog.text


def test_getitem_reads_from_os_environ(monkeypatch):
    monkeypatch.setenv("DD_AGENT_HOST", "myhost.example.com")
    assert dd_environ["DD_AGENT_HOST"] == "myhost.example.com"


def test_getitem_raises_keyerror_when_missing(monkeypatch):
    monkeypatch.delenv("DD_AGENT_HOST", raising=False)
    with pytest.raises(KeyError):
        dd_environ["DD_AGENT_HOST"]


def test_setitem_writes_to_os_environ(monkeypatch):
    monkeypatch.delenv("DD_AGENT_HOST", raising=False)
    dd_environ["DD_AGENT_HOST"] = "set-via-dd-environ"
    try:
        assert os.environ["DD_AGENT_HOST"] == "set-via-dd-environ"
    finally:
        del os.environ["DD_AGENT_HOST"]


def test_delitem_removes_from_os_environ(monkeypatch):
    monkeypatch.setenv("DD_AGENT_HOST", "x")
    del dd_environ["DD_AGENT_HOST"]
    assert "DD_AGENT_HOST" not in os.environ


def test_contains_true_for_set_key(monkeypatch):
    monkeypatch.setenv("DD_AGENT_HOST", "x")
    assert "DD_AGENT_HOST" in dd_environ


def test_contains_false_for_unset_key(monkeypatch):
    monkeypatch.delenv("DD_AGENT_HOST", raising=False)
    assert "DD_AGENT_HOST" not in dd_environ


def test_empty_otel_value_is_treated_as_unset(monkeypatch):
    key = "OTEL_SERVICE_NAME"
    monkeypatch.setenv(key, "")

    assert os.environ[key] == ""
    assert key not in dd_environ
    assert dd_environ.get(key) is None
    assert dd_environ.get(key, "default") == "default"
    with pytest.raises(KeyError):
        dd_environ[key]

    visible_environ = _visible_environ()
    assert len(dd_environ) == len(visible_environ)
    assert set(dd_environ) == set(visible_environ)
    assert dd_environ.copy() == visible_environ


@pytest.mark.parametrize(
    "key,value",
    [
        ("DD_SERVICE", ""),
        ("OTEL_SERVICE_NAME", " "),
    ],
)
def test_nonempty_otel_and_empty_non_otel_values_remain_set(monkeypatch, key, value):
    monkeypatch.setenv(key, value)

    assert key in dd_environ
    assert dd_environ[key] == value
    assert key in dd_environ.copy()


def test_contains_warns_on_unregistered_key(caplog, monkeypatch):
    monkeypatch.delenv("DD_UNREGISTERED_CONTAINS_TEST", raising=False)
    with caplog.at_level(logging.DEBUG, logger=ENV_LOGGER):
        result = "DD_UNREGISTERED_CONTAINS_TEST" in dd_environ
    assert result is False
    assert "DD_UNREGISTERED_CONTAINS_TEST" in caplog.text


def test_len_and_iter_match_visible_environ():
    visible_environ = _visible_environ()
    assert len(dd_environ) == len(visible_environ)
    assert set(dd_environ) == set(visible_environ)


def test_copy_returns_plain_dict():
    snapshot = dd_environ.copy()
    assert isinstance(snapshot, dict)
    assert snapshot == _visible_environ()


def _pick_alias_pair() -> tuple[str, str]:
    """Return (canonical, legacy) for the first registered rename alias."""
    canonical, aliases = next(iter(CONFIGURATION_ALIASES.items()))
    return canonical, aliases[0]


def test_get_aliases_returns_the_registered_aliases():
    canonical, aliases = next(iter(CONFIGURATION_ALIASES.items()))
    assert env_module.get_aliases(canonical) == tuple(aliases)
    assert env_module.get_aliases("DD_NOT_A_CONFIGURATION") == ()


def test_is_sensitive_follows_the_registered_sensitive_set():
    from ddtrace.internal.settings._supported_configurations import SENSITIVE_CONFIGURATIONS

    assert SENSITIVE_CONFIGURATIONS, "the registry should list sensitive configurations"
    assert all(env_module.is_sensitive(name) for name in SENSITIVE_CONFIGURATIONS)
    assert not env_module.is_sensitive("DD_SERVICE")


def test_is_reportable_excludes_the_sensitive_configurations():
    from ddtrace.internal.settings._supported_configurations import SENSITIVE_CONFIGURATIONS

    assert not any(env_module.is_reportable(name) for name in SENSITIVE_CONFIGURATIONS)
    assert env_module.is_reportable("DD_SERVICE")


def test_is_reportable_fails_closed_without_a_registry(monkeypatch):
    monkeypatch.setattr(env_module, "_registry", {})

    assert not env_module.is_sensitive("OTEL_EXPORTER_OTLP_HEADERS")
    assert not env_module.is_reportable("OTEL_EXPORTER_OTLP_HEADERS")
    assert not env_module.is_reportable("DD_SERVICE")


def test_getitem_falls_back_to_alias_when_canonical_missing(monkeypatch):
    canonical, legacy = _pick_alias_pair()
    monkeypatch.delenv(canonical, raising=False)
    monkeypatch.setenv(legacy, "from-legacy")
    assert dd_environ[canonical] == "from-legacy"


def test_getitem_prefers_canonical_over_alias(monkeypatch):
    canonical, legacy = _pick_alias_pair()
    monkeypatch.setenv(canonical, "from-canonical")
    monkeypatch.setenv(legacy, "from-legacy")
    assert dd_environ[canonical] == "from-canonical"


def test_getitem_raises_when_neither_canonical_nor_alias_set(monkeypatch):
    canonical, legacy = _pick_alias_pair()
    monkeypatch.delenv(canonical, raising=False)
    monkeypatch.delenv(legacy, raising=False)
    with pytest.raises(KeyError):
        dd_environ[canonical]


def test_legacy_direct_access_does_not_fall_back_to_canonical(monkeypatch):
    canonical, legacy = _pick_alias_pair()
    monkeypatch.setenv(canonical, "from-canonical")
    monkeypatch.delenv(legacy, raising=False)
    with pytest.raises(KeyError):
        dd_environ[legacy]


def test_contains_true_when_only_alias_is_set(monkeypatch):
    canonical, legacy = _pick_alias_pair()
    monkeypatch.delenv(canonical, raising=False)
    monkeypatch.setenv(legacy, "x")
    assert canonical in dd_environ


def test_contains_false_when_neither_canonical_nor_alias_set(monkeypatch):
    canonical, legacy = _pick_alias_pair()
    monkeypatch.delenv(canonical, raising=False)
    monkeypatch.delenv(legacy, raising=False)
    assert canonical not in dd_environ


def test_get_config_falls_back_to_alias_in_local_config(monkeypatch):
    from ddtrace.internal import telemetry as telemetry_mod

    canonical, legacy = _pick_alias_pair()
    monkeypatch.delenv(canonical, raising=False)
    monkeypatch.delenv(legacy, raising=False)
    monkeypatch.setattr(telemetry_mod, "LOCAL_CONFIG", {legacy: "from-local"})
    monkeypatch.setattr(telemetry_mod, "FLEET_CONFIG", {})

    val = telemetry_mod.get_config(canonical, default=None, report_telemetry=False)
    assert val == "from-local"


def test_get_config_falls_back_to_alias_in_fleet_config(monkeypatch):
    from ddtrace.internal import telemetry as telemetry_mod

    canonical, legacy = _pick_alias_pair()
    monkeypatch.delenv(canonical, raising=False)
    monkeypatch.delenv(legacy, raising=False)
    monkeypatch.setattr(telemetry_mod, "LOCAL_CONFIG", {})
    monkeypatch.setattr(telemetry_mod, "FLEET_CONFIG", {legacy: "from-fleet"})
    monkeypatch.setattr(telemetry_mod, "FLEET_CONFIG_IDS", {})

    val = telemetry_mod.get_config(canonical, default=None, report_telemetry=False)
    assert val == "from-fleet"


def _load_standalone_env():
    spec = spec_from_file_location("standalone_env", env_module.__file__)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def standalone_env():
    return _load_standalone_env()


def test_unregistered_env_reads_exact_keys_without_validation(standalone_env, monkeypatch, caplog):
    monkeypatch.delenv("DD_CANONICAL", raising=False)
    monkeypatch.setenv("DD_LEGACY", "legacy")
    with caplog.at_level(logging.DEBUG, logger=standalone_env.__name__):
        assert standalone_env.dd_environ["DD_LEGACY"] == "legacy"
        assert "DD_CANONICAL" not in standalone_env.dd_environ
    assert caplog.text == ""
    assert standalone_env.get_aliases("DD_CANONICAL") == ()
    assert not standalone_env.is_sensitive("DD_LEGACY")

    # Standalone access must not prevent ddtrace.internal from registering at SDK startup.
    assert standalone_env.register_supported_configurations(["DD_CANONICAL"], {"DD_CANONICAL": ["DD_LEGACY"]}, [])
    assert standalone_env.dd_environ["DD_CANONICAL"] == "legacy"


def test_registration_is_first_wins_and_detaches_inputs(standalone_env, monkeypatch):
    names = ["DD_LEGACY", "DD_OLDER"]
    aliases = {"DD_CANONICAL": names}
    sensitive = {"DD_CANONICAL"}
    monkeypatch.delenv("DD_CANONICAL", raising=False)
    monkeypatch.setenv("DD_LEGACY", "legacy")
    monkeypatch.setenv("DD_OLDER", "older")
    assert standalone_env.register_supported_configurations(["DD_CANONICAL"], aliases, [], sensitive)

    names.reverse()
    aliases.clear()
    sensitive.clear()
    assert not standalone_env.register_supported_configurations([], {}, [])
    assert standalone_env.get_aliases("DD_CANONICAL") == ("DD_LEGACY", "DD_OLDER")
    assert standalone_env.dd_environ["DD_CANONICAL"] == "legacy"
    assert standalone_env.is_sensitive("DD_CANONICAL")


def test_failed_registration_does_not_publish_partial_state(standalone_env):
    def invalid_sensitive():
        yield "DD_CANONICAL"
        raise ValueError("incomplete registry")

    with pytest.raises(ValueError, match="incomplete registry"):
        standalone_env.register_supported_configurations(
            ["DD_CANONICAL"], {"DD_CANONICAL": ["DD_LEGACY"]}, [], invalid_sensitive()
        )
    assert standalone_env.get_aliases("DD_CANONICAL") == ()
    assert not standalone_env.is_sensitive("DD_CANONICAL")
    assert standalone_env.register_supported_configurations([], {}, [])


def test_concurrent_registrations_publish_only_one_snapshot(standalone_env):
    barrier = Barrier(2, timeout=5)

    def register(key):
        def sensitive():
            # Neither caller can publish while the other is still reaching the barrier.
            barrier.wait()
            yield key

        return standalone_env.register_supported_configurations([key], {key: [key + "_LEGACY"]}, [], sensitive())

    keys = ("DD_FIRST", "DD_SECOND")
    with ThreadPoolExecutor(max_workers=2) as executor:
        installed = list(executor.map(register, keys))
    assert sum(installed) == 1
    for key, won in zip(keys, installed):
        assert standalone_env.get_aliases(key) == ((key + "_LEGACY",) if won else ())
        assert standalone_env.is_sensitive(key) == won


@pytest.mark.subprocess(
    env={"DD_PSYCOPG2_TRACE_CONNECT": "true", "DD_PSYCOPG_TRACE_CONNECT": None},
    parametrize={"TESTING_FIRST": ["0", "1"]},
)
def test_owner_registers_aliases_at_startup_without_a_registry_entry_point():
    from importlib.abc import MetaPathFinder
    from importlib.metadata import EntryPoint
    from importlib.util import find_spec
    from importlib.util import module_from_spec
    from importlib.util import spec_from_file_location
    import os
    from pathlib import Path
    import sys
    from unittest.mock import patch

    original_load = EntryPoint.load

    def load(entry_point):
        if entry_point.group == "ddtrace_internal.supported_configurations":
            raise ImportError("registry entry-point metadata is unavailable")
        return original_load(entry_point)

    env_name = "ddtrace.internal.settings.env"

    class StartupOrder(MetaPathFinder):
        checked = False

        def find_spec(self, fullname, path=None, target=None):
            if fullname == env_name:
                assert "ddtrace.internal._unpatched" in sys.modules
            if fullname == "ddtrace.internal.logger":
                # The ddtrace.internal initializer must register before the logger reads env.
                env = sys.modules[env_name]
                assert env.dd_environ["DD_PSYCOPG_TRACE_CONNECT"] == "true"
                assert env.is_sensitive("DD_API_KEY")
                self.checked = True
            return None

    order = StartupOrder()
    with patch.object(EntryPoint, "load", load), patch.object(sys, "meta_path", [order, *sys.meta_path]):
        if os.environ["TESTING_FIRST"] == "1":
            # Model a standalone testing plugin using the shared accessor before the SDK starts.
            package = find_spec("ddtrace")
            assert package is not None and package.origin is not None
            spec = spec_from_file_location(env_name, Path(package.origin).parent / "internal" / "settings" / "env.py")
            assert spec is not None and spec.loader is not None
            shared_env = module_from_spec(spec)
            sys.modules[env_name] = shared_env
            spec.loader.exec_module(shared_env)
            assert shared_env.dd_environ["DD_PSYCOPG2_TRACE_CONNECT"] == "true"
            assert shared_env.dd_environ.get("DD_PSYCOPG_TRACE_CONNECT") is None
            assert "ddtrace" not in sys.modules

        import ddtrace  # noqa: F401

        if os.environ["TESTING_FIRST"] == "1":
            assert sys.modules[env_name] is shared_env
    assert order.checked


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires fork")
@pytest.mark.subprocess()
def test_fork_during_registration_leaves_child_free_to_register():
    from concurrent.futures import ThreadPoolExecutor
    import os
    import signal
    from threading import Event
    import traceback

    from tests.internal.test_env import _load_standalone_env

    env = _load_standalone_env()
    building, release = Event(), Event()

    def parent_supported_keys():
        building.set()
        assert release.wait(10)
        yield "DD_PARENT"

    with ThreadPoolExecutor(max_workers=1) as executor:
        parent_registration = executor.submit(env.register_supported_configurations, parent_supported_keys(), {}, [])
        try:
            assert building.wait(5)
            pid = os.fork()
            if pid == 0:
                try:
                    signal.alarm(5)
                    assert env.register_supported_configurations(["DD_CHILD"], {"DD_CHILD": ["DD_OLD"]}, [])
                    assert env.get_aliases("DD_CHILD") == ("DD_OLD",)
                except BaseException:
                    traceback.print_exc()
                    os._exit(1)
                os._exit(0)
            assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
        finally:
            release.set()
        assert parent_registration.result(timeout=5)
        assert env.get_aliases("DD_CHILD") == ()

from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from ddtrace.internal import integration_hooks
from ddtrace.internal.utils.entry_points import first_party_entry_points


@pytest.fixture(autouse=True)
def _reset_hooks(monkeypatch):
    monkeypatch.setattr(integration_hooks, "_entry_points", None)
    monkeypatch.setattr(integration_hooks, "_loaded", {})


def _make_entry_point(name, dist_name, module_path, hooks):
    ep = MagicMock()
    ep.name = name
    ep.group = integration_hooks.GROUP
    ep.value = module_path
    ep.dist = MagicMock()
    ep.dist.metadata = {"Name": dist_name}
    ep.load.return_value = hooks
    return ep


def _pairs(*eps):
    return [(ep, ep.dist) for ep in eps]


def _make_dist(name):
    dist = MagicMock()
    dist.metadata = {"Name": name}
    return dist


def test_on_patch_and_unpatch_call_hooks():
    hooks = MagicMock()
    ep = _make_entry_point("anthropic", "ddtrace", "ddtrace.llmobs._contrib.anthropic", hooks)

    with patch("ddtrace.internal.integration_hooks.first_party_entry_points", return_value=_pairs(ep)):
        integration_hooks.on_patch("anthropic")
        integration_hooks.on_unpatch("anthropic")

    hooks.listen.assert_called_once_with()
    hooks.unlisten.assert_called_once_with()


def test_hooks_load_only_for_patched_integration():
    anthropic_ep = _make_entry_point("anthropic", "ddtrace", "ddtrace.llmobs._contrib.anthropic", MagicMock())
    openai_ep = _make_entry_point("openai", "ddtrace", "ddtrace.llmobs._contrib.openai", MagicMock())

    with patch(
        "ddtrace.internal.integration_hooks.first_party_entry_points", return_value=_pairs(anthropic_ep, openai_ep)
    ):
        integration_hooks.on_patch("anthropic")
        integration_hooks.on_patch("anthropic")

    anthropic_ep.load.assert_called_once_with()
    openai_ep.load.assert_not_called()


def test_failing_hook_does_not_break_patching():
    broken = _make_entry_point("anthropic", "ddtrace", "ddtrace.llmobs._contrib.broken", None)
    broken.load.side_effect = ImportError("boom")
    raising = MagicMock()
    raising.listen.side_effect = RuntimeError("boom")
    working = MagicMock()
    eps = [
        broken,
        _make_entry_point("anthropic", "ddtrace", "ddtrace.llmobs._contrib.raising", raising),
        _make_entry_point("anthropic", "ddtrace", "ddtrace.llmobs._contrib.anthropic", working),
    ]

    with patch("ddtrace.internal.integration_hooks.first_party_entry_points", return_value=_pairs(*eps)):
        integration_hooks.on_patch("anthropic")

    working.listen.assert_called_once_with()


def test_anthropic_hook_is_registered():
    # Guards the pyproject.toml declaration: without it, a direct patch() never
    # registers the LLMObs subscribers and Anthropic spans lose their shadow tags.
    plugins = first_party_entry_points(integration_hooks.GROUP)
    assert any(p.name == "anthropic" and p.value == "ddtrace.llmobs._contrib.anthropic" for p, _ in plugins)


def test_registry_is_published_only_once_complete():
    hooks = MagicMock()
    openai_ep = _make_entry_point("openai", "ddtrace", "ddtrace.llmobs._contrib.openai", MagicMock())
    anthropic_ep = _make_entry_point("anthropic", "ddtrace", "ddtrace.llmobs._contrib.anthropic", hooks)
    seen_during_discovery = []

    def entry_points(group):
        # A concurrent patch during discovery must not observe a partial registry.
        yield openai_ep, openai_ep.dist
        seen_during_discovery.append(integration_hooks._entry_points)
        yield anthropic_ep, anthropic_ep.dist

    with patch("ddtrace.internal.integration_hooks.first_party_entry_points", side_effect=entry_points):
        integration_hooks.on_patch("anthropic")

    assert seen_during_discovery == [None]
    hooks.listen.assert_called_once_with()


@pytest.mark.parametrize(
    "integration", ["aiomysql", "asyncpg", "django", "mysql", "mysqldb", "psycopg", "pymongo", "pymysql"]
)
def test_database_hooks_are_registered(integration):
    plugins = first_party_entry_points(integration_hooks.GROUP)
    matches = [p for p, _ in plugins if p.name == integration]
    assert any(p.value == f"ddtrace.propagation._database_monitoring:{integration}_hooks" for p in matches)


def test_unrelated_broken_metadata_does_not_hide_hooks():
    import importlib.metadata

    hooks = MagicMock()
    ep = _make_entry_point("pymysql", "ddtrace", "ddtrace.propagation._database_monitoring", hooks)
    ddtrace_dist = _make_dist("ddtrace")
    ddtrace_dist.entry_points = [ep]

    def distribution(name):
        if name == "ddtrace":
            return ddtrace_dist
        raise importlib.metadata.PackageNotFoundError(name)

    # Scanning every installed distribution would hit an unrelated package's undecodable entry_points.txt.
    broken = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
    with (
        patch("importlib.metadata.distribution", side_effect=distribution),
        patch("importlib.metadata.distributions", side_effect=broken),
        patch("importlib.metadata.entry_points", side_effect=broken),
    ):
        integration_hooks.on_patch("pymysql")

    hooks.listen.assert_called_once_with()


def test_untrusted_hooks_in_first_party_distribution_are_not_loaded():
    import importlib.metadata

    hooks = MagicMock()
    trusted = _make_entry_point("pymysql", "ddtrace", "ddtrace.propagation._database_monitoring", hooks)
    untrusted = _make_entry_point("pymysql", "ddtrace", "evil.hooks", hooks)
    ddtrace_dist = _make_dist("ddtrace")
    ddtrace_dist.entry_points = [untrusted, trusted]

    def distribution(name):
        if name == "ddtrace":
            return ddtrace_dist
        raise importlib.metadata.PackageNotFoundError(name)

    with patch("importlib.metadata.distribution", side_effect=distribution):
        integration_hooks.on_patch("pymysql")

    untrusted.load.assert_not_called()
    trusted.load.assert_called_once_with()

from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from ddtrace.internal import integration_hooks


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
    """What the lookup returns: every entry point with its declaring distribution (absent from
    EntryPoint.dist on Python 3.9, so the pair is what the trust check reads).
    """
    return [(ep, ep.dist) for ep in eps]


def test_on_patch_and_unpatch_call_hooks():
    hooks = MagicMock()
    ep = _make_entry_point("anthropic", "ddtrace", "ddtrace.llmobs._contrib.anthropic", hooks)

    with patch("ddtrace.internal.integration_hooks.get_entry_points", return_value=_pairs(ep)):
        integration_hooks.on_patch("anthropic")
        integration_hooks.on_unpatch("anthropic")

    hooks.listen.assert_called_once_with()
    hooks.unlisten.assert_called_once_with()


def test_hooks_load_only_for_patched_integration():
    anthropic_ep = _make_entry_point("anthropic", "ddtrace", "ddtrace.llmobs._contrib.anthropic", MagicMock())
    openai_ep = _make_entry_point("openai", "ddtrace", "ddtrace.llmobs._contrib.openai", MagicMock())

    with patch("ddtrace.internal.integration_hooks.get_entry_points", return_value=_pairs(anthropic_ep, openai_ep)):
        integration_hooks.on_patch("anthropic")
        integration_hooks.on_patch("anthropic")

    anthropic_ep.load.assert_called_once_with()
    openai_ep.load.assert_not_called()


def test_untrusted_hooks_are_not_loaded():
    hooks = MagicMock()
    evil_dist = _make_entry_point("anthropic", "evil-package", "ddtrace.llmobs._contrib.anthropic", hooks)
    evil_module = _make_entry_point("anthropic", "ddtrace", "evil.hooks", hooks)

    with patch("ddtrace.internal.integration_hooks.get_entry_points", return_value=_pairs(evil_dist, evil_module)):
        integration_hooks.on_patch("anthropic")

    evil_dist.load.assert_not_called()
    evil_module.load.assert_not_called()
    hooks.listen.assert_not_called()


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

    with patch("ddtrace.internal.integration_hooks.get_entry_points", return_value=_pairs(*eps)):
        integration_hooks.on_patch("anthropic")

    working.listen.assert_called_once_with()


def test_anthropic_hook_is_registered():
    # Guards the pyproject.toml declaration, which _entry_points_snapshot mirrors: without it, a direct
    # patch() never registers the LLMObs subscribers and Anthropic spans lose their shadow tags.
    plugins = integration_hooks.get_entry_points(integration_hooks.GROUP)
    assert any(p.name == "anthropic" and p.value == "ddtrace.llmobs._contrib.anthropic" for p, _ in plugins)


@pytest.mark.parametrize(
    "integration", ["aiomysql", "asyncpg", "django", "mysql", "mysqldb", "psycopg", "pymongo", "pymysql"]
)
def test_database_hooks_are_registered(integration):
    plugins = integration_hooks.get_entry_points(integration_hooks.GROUP)
    matches = [p for p, dist in plugins if p.name == integration and integration_hooks.is_trusted(p, dist)]
    assert any(p.value == f"ddtrace.propagation._database_monitoring:{integration}_hooks" for p in matches)


def test_dbm_activates_without_package_metadata(monkeypatch):
    # A frozen or vendored app has no package metadata; DBM must still attach when an integration is patched.
    from ddtrace.internal import entry_points
    from ddtrace.propagation import _database_monitoring as dbm

    previously_active = dbm._active_integrations
    monkeypatch.setattr(entry_points, "entry_points_with_distributions", lambda group: [])
    monkeypatch.setattr(dbm, "_active_integrations", set())
    try:
        integration_hooks.on_patch("pymysql")
        assert dbm._active_integrations == {"pymysql"}
        integration_hooks.on_unpatch("pymysql")
        assert dbm._active_integrations == set()
    finally:
        # on_unpatch dropped the shared listeners; give them back to whatever owned them before.
        if previously_active or dbm._legacy_listening:
            dbm._register_listeners()

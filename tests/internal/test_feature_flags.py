from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from ddtrace.internal import feature_flags


@pytest.fixture(autouse=True)
def _reset_provider(monkeypatch):
    monkeypatch.setattr(feature_flags, "_implementation", None)
    monkeypatch.setattr(feature_flags, "_plugins", None)


def _make_entry_point(dist_name, module_path, implementation):
    ep = MagicMock()
    ep.name = "openfeature"
    ep.group = feature_flags.GROUP
    ep.value = module_path
    ep.dist = MagicMock()
    ep.dist.metadata = {"Name": dist_name}
    ep.load.return_value = implementation
    return ep


def _pairs(*eps, dists=None):
    """What the lookup returns: every entry point with its declaring distribution (absent from
    EntryPoint.dist on Python 3.9, so the pair is what the trust check reads).
    """
    if dists is None:
        dists = [ep.dist for ep in eps]
    return list(zip(eps, dists))


def _make_dist(name):
    dist = MagicMock()
    dist.metadata = {"Name": name}
    return dist


def test_calls_are_delegated_to_the_loaded_provider():
    implementation = MagicMock()
    ep = _make_entry_point("ddtrace", "ddtrace.internal.openfeature._feature_flags", implementation)

    with patch("ddtrace.internal.feature_flags.get_entry_points", return_value=_pairs(ep)):
        feature_flags.enable_remote_config()
        feature_flags.set_domain_provider("domain")

    ep.load.assert_called_once_with()
    implementation.enable_remote_config.assert_called_once_with()
    implementation.set_domain_provider.assert_called_once_with("domain")


def test_untrusted_provider_is_not_loaded():
    implementation = MagicMock()
    evil_dist = _make_entry_point("evil-package", "ddtrace.internal.openfeature._feature_flags", implementation)
    evil_module = _make_entry_point("ddtrace", "evil.flags", implementation)

    with patch("ddtrace.internal.feature_flags.get_entry_points", return_value=_pairs(evil_dist, evil_module)):
        with pytest.raises(LookupError):
            feature_flags.set_domain_provider("domain")

    evil_dist.load.assert_not_called()
    evil_module.load.assert_not_called()
    implementation.set_domain_provider.assert_not_called()


def test_provider_without_entry_point_dist_uses_paired_distribution():
    """Without EntryPoint.dist (the legacy API of Python < 3.10), the paired distribution decides trust."""
    implementation = MagicMock()
    ep = _make_entry_point("ddtrace", "ddtrace.internal.openfeature._feature_flags", implementation)
    del ep.dist

    with patch(
        "ddtrace.internal.feature_flags.get_entry_points", return_value=_pairs(ep, dists=[_make_dist("ddtrace")])
    ):
        feature_flags.set_domain_provider("domain")

    implementation.set_domain_provider.assert_called_once_with("domain")


def test_provider_without_entry_point_dist_untrusted_distribution():
    """Without EntryPoint.dist, a first-party module path alone does not make the provider trusted."""
    implementation = MagicMock()
    ep = _make_entry_point("evil", "ddtrace.internal.openfeature._feature_flags", implementation)
    del ep.dist

    with patch("ddtrace.internal.feature_flags.get_entry_points", return_value=_pairs(ep, dists=[_make_dist("evil")])):
        with pytest.raises(LookupError):
            feature_flags.set_domain_provider("domain")

    ep.load.assert_not_called()


def test_missing_provider_raises():
    with patch("ddtrace.internal.feature_flags.get_entry_points", return_value=[]):
        with pytest.raises(LookupError):
            feature_flags.enable_remote_config()


def test_failed_load_is_retried():
    implementation = MagicMock()
    ep = _make_entry_point("ddtrace", "ddtrace.internal.openfeature._feature_flags", implementation)
    ep.load.side_effect = [ImportError("transient"), implementation]

    with patch("ddtrace.internal.feature_flags.get_entry_points", return_value=_pairs(ep)):
        with pytest.raises(LookupError):
            feature_flags.set_domain_provider("domain")
        feature_flags.set_domain_provider("domain")

    assert ep.load.call_count == 2
    implementation.set_domain_provider.assert_called_once_with("domain")


def test_openfeature_provider_is_registered():
    from ddtrace.internal.openfeature import _feature_flags

    assert feature_flags._get_implementation() is _feature_flags


def test_missing_provider_is_discovered_once():
    with patch("ddtrace.internal.feature_flags.get_entry_points", return_value=[]) as discover:
        for _ in range(10):
            with pytest.raises(LookupError):
                feature_flags.set_domain_provider("domain")
    assert discover.call_count == 1

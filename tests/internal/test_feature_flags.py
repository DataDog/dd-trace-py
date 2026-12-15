from importlib import metadata
from types import SimpleNamespace

import pytest

from ddtrace.internal import feature_flags


@pytest.mark.parametrize(
    "distribution_name,module,trusted",
    [
        ("ddtrace", "ddtrace.internal.openfeature._feature_flags", True),
        ("unrelated-package", "ddtrace.internal.openfeature._feature_flags", False),
        ("ddtrace", "unrelated.flags", False),
    ],
)
def test_discovery_checks_declaring_distribution_and_module(monkeypatch, distribution_name, module, trusted):
    # Construct the entry point without a distribution, as on Python 3.9.
    entry_point = metadata.EntryPoint("openfeature", module, feature_flags.GROUP)

    def distribution(name):
        if name != "ddtrace":
            raise metadata.PackageNotFoundError(name)
        return SimpleNamespace(metadata={"Name": distribution_name}, entry_points=[entry_point])

    monkeypatch.setattr(metadata, "distribution", distribution)

    assert feature_flags._discover_plugins() == ([entry_point] if trusted else [])

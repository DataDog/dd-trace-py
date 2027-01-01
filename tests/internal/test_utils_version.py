import re

import pytest

from ddtrace.internal.utils.semver import pep440_to_semver
from ddtrace.internal.utils.version import _pep440_to_semver
from ddtrace.internal.utils.version import parse_version
from ddtrace.version import __version__


def _assert_and_get_version_agent_format(version_agent_format):
    assert re.match(
        r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-((?:0|[1-9]\d*|\d*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9]\d*|\d*["
        r"a-zA-Z-][0-9a-zA-Z-]*))*))?(?:\+([0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*))?$",
        version_agent_format,
    )


@pytest.mark.parametrize(
    "version_str,expected",
    [
        ("5", (5, 0, 0)),
        ("0.5", (0, 5, 0)),
        ("0.5.0", (0, 5, 0)),
        ("1.0.0", (1, 0, 0)),
        ("1.2.0", (1, 2, 0)),
        ("1.2.8", (1, 2, 8)),
        ("2.0.0rc1", (2, 0, 0)),
        ("2.0.0-rc1", (2, 0, 0)),
        ("2.0.0 here be dragons", (2, 0, 0)),
        ("2020.6.19", (2020, 6, 19)),
        ("beta 1.0.0", (0, 0, 0)),
        ("no version found", (0, 0, 0)),
        ("", (0, 0, 0)),
    ],
)
def test_parse_version(version_str: str, expected: tuple[int, int, int]) -> None:
    """Ensure parse_version helper properly parses versions"""
    assert parse_version(version_str) == expected


def test_default_version_agent_format():
    version_agent_format = _pep440_to_semver()
    _assert_and_get_version_agent_format(version_agent_format)


@pytest.mark.parametrize(
    "version_str,expected",
    [
        ("0.5.0", "0.5.0"),
        ("1.0.0", "1.0.0"),
        ("1.2.0", "1.2.0"),
        ("1.2.8", "1.2.8"),
        ("2.0.0rc1", "2.0.0-rc1"),
        ("2.0.0-rc1", "2.0.0-rc1"),
        ("2020.6.19", "2020.6.19"),
        ("2.0.0.dev1234", "2.0.0-dev1234"),
        ("2.0.0.dev", "2.0.0-dev"),
    ],
)
def test_version_agent_format(version_str: str, expected: str) -> None:
    version_agent_format = _pep440_to_semver(version_str)
    assert version_agent_format == expected
    _assert_and_get_version_agent_format(version_agent_format)


@pytest.mark.parametrize("missing_version", [None, ""])
def test_pep440_to_semver_handles_missing_version(monkeypatch, missing_version):
    # __version__ can be None if importlib.metadata.version() returned None
    # (e.g. stale coexisting ddtrace-*.dist-info dirs). _pep440_to_semver must
    # not raise TypeError in that case, which used to crash import ddtrace.auto.
    # See issue #18804.
    import ddtrace.internal.utils.version as version_module

    monkeypatch.setattr(version_module, "__version__", missing_version)
    assert _pep440_to_semver(None) == "0.0.0"
    assert _pep440_to_semver("") == "0.0.0"


@pytest.mark.parametrize("missing_version", [None, ""])
def test_version_module_falls_back_when_metadata_version_is_missing(monkeypatch, missing_version):
    # importlib.metadata.version() can return None instead of raising (issue #18804).
    # Load ddtrace/version.py in isolation so the real module is left untouched.
    import importlib.metadata
    import importlib.util

    import ddtrace.version

    monkeypatch.setattr(importlib.metadata, "version", lambda _name: missing_version)
    spec = importlib.util.spec_from_file_location("_isolated_ddtrace_version", ddtrace.version.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.__version__ == "0.0.0"


@pytest.mark.parametrize(
    "version_str, expected",
    [
        ("1.7.1", "1.7.1"),
        ("1.7.1rc2", "1.7.1-rc2"),
        ("1.7.1rc2.dev3", "1.7.1-rc2.dev3"),
        ("1.7.1.dev3+gf258c7d9", "1.7.1-dev3+gf258c7d9"),
    ],
)
def test_pep440_to_semver(version_str: str, expected: str) -> None:
    """The rc/dev pre-release formatting the telemetry inputs used to duplicate, local versions included."""
    assert pep440_to_semver(version_str) == expected


def test_pep440_to_semver_formats_the_shipped_version() -> None:
    """The shipped version formats as valid SemVer, like every version the Agent is sent."""
    _assert_and_get_version_agent_format(pep440_to_semver(__version__))

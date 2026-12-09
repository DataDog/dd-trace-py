"""Tests for the supported-configurations registry checker's source scan."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
import textwrap
import types
from typing import Any
from typing import Optional

import pytest


_SCRIPT_PATH: pathlib.Path = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "supported_configurations.py"
_SPEC: Optional[importlib.machinery.ModuleSpec] = importlib.util.spec_from_file_location(
    "supported_configurations", _SCRIPT_PATH
)
assert _SPEC is not None and _SPEC.loader is not None
_MODULE: types.ModuleType = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MODULE)


def _registry(*names: str) -> dict[str, Any]:
    return {"supportedConfigurations": {name: [{}] for name in names}}


@pytest.fixture
def isolated_package_roots(monkeypatch, tmp_path):
    """Make the scanner see an empty checkout and no installed split packages unless a test adds some.

    The real checkout's ``ddtrace/`` is not available where this suite runs against an installed ddtrace (CI), so
    point the default scan root at an empty one and stub the integration list read from ``ddtrace/_monkey.py``.
    """
    repo_root = tmp_path / "repo"
    (repo_root / "ddtrace").mkdir(parents=True)
    monkeypatch.setattr(_MODULE, "REPO_ROOT", repo_root)
    monkeypatch.setattr(_MODULE, "_patch_modules", lambda: ([], set()))
    _MODULE._package_source_roots.cache_clear()
    monkeypatch.setattr(_MODULE, "_package_source_roots", lambda: ())
    monkeypatch.setattr(_MODULE, "_STRING_CONSTANTS_CACHE", {})


def test_check_registry_reports_unregistered_var_in_extra_root(tmp_path, capsys, isolated_package_roots):
    (tmp_path / "mod.py").write_text('import os\nos.environ.get("DD_PACKAGE_ONLY_VAR")\n')

    assert _MODULE.check_registry(_registry("DD_OTHER"), scan_roots=[tmp_path]) == 1

    out = capsys.readouterr().out
    assert "DD_PACKAGE_ONLY_VAR" in out
    assert str(tmp_path) in out


def test_check_registry_excludes_only_known_upstream_provider_hooks(tmp_path, capsys, isolated_package_roots):
    source = tmp_path / "mod.py"
    source.write_text('import os\nos.environ.get("OTEL_PYTHON_EXPORTER_OTLP_HTTP_CREDENTIAL_PROVIDER")\n')
    assert _MODULE.check_registry(_registry(), scan_roots=[tmp_path]) == 0
    capsys.readouterr()

    source.write_text('import os\nos.environ.get("OTEL_PYTHON_EXPORTER_OTLP_UNKNOWN_CREDENTIAL_PROVIDER")\n')
    assert _MODULE.check_registry(_registry(), scan_roots=[tmp_path]) == 1
    assert "OTEL_PYTHON_EXPORTER_OTLP_UNKNOWN_CREDENTIAL_PROVIDER" in capsys.readouterr().out


def test_check_registry_accepts_registered_var_in_extra_root(tmp_path, isolated_package_roots):
    (tmp_path / "mod.py").write_text('import os\nos.environ.get("DD_PACKAGE_ONLY_VAR")\n')

    assert _MODULE.check_registry(_registry("DD_PACKAGE_ONLY_VAR"), scan_roots=[tmp_path]) == 0


def test_check_registry_default_roots_are_ddtrace_and_installed_packages(
    tmp_path, capsys, monkeypatch, isolated_package_roots
):
    monkeypatch.setattr(_MODULE, "_package_source_roots", lambda: (("_ddtrace_internal", tmp_path),))
    (tmp_path / "mod.py").write_text('X = "DD_INSTALLED_PACKAGE_VAR"\n')

    assert _MODULE.check_registry(_registry()) == 1

    out = capsys.readouterr().out
    assert "DD_INSTALLED_PACKAGE_VAR" in out
    assert str(_MODULE.REPO_ROOT / "ddtrace") in out


def test_check_registry_default_roots_without_packages_scan_only_ddtrace(capsys, isolated_package_roots):
    # Nothing installed: only ddtrace/ is scanned, exactly as before the packages existed.
    _MODULE.check_registry(_registry())

    first_line = capsys.readouterr().out.splitlines()[0]
    assert first_line == f"Scanning for env vars in: {_MODULE.REPO_ROOT / 'ddtrace'}"


def test_package_source_roots_finds_installed_packages(tmp_path, monkeypatch):
    # Fake every split package, not just one: in the package-split final state several _ddtrace_*
    # distributions are installed alongside each other, and a genuine one in site-packages must not
    # leak into the result. The fakes are regular packages first on sys.path, so find_spec resolves
    # each name to its fake root instead of the installed copy.
    packages = {name: tmp_path / name for name in _MODULE.SPLIT_PACKAGES}
    for name, package in packages.items():
        package.mkdir()
        (package / "__init__.py").write_text("")
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    _MODULE._package_source_roots.cache_clear()
    try:
        assert _MODULE._package_source_roots() == tuple((name, packages[name]) for name in _MODULE.SPLIT_PACKAGES)
    finally:
        _MODULE._package_source_roots.cache_clear()
        for name in packages:
            sys.modules.pop(name, None)


def test_package_source_roots_skips_missing_packages(monkeypatch):
    monkeypatch.setattr(sys, "path", [p for p in sys.path if "_ddtrace" not in p])
    monkeypatch.setattr(_MODULE, "SPLIT_PACKAGES", ("_ddtrace_does_not_exist",))
    _MODULE._package_source_roots.cache_clear()
    try:
        assert _MODULE._package_source_roots() == ()
    finally:
        _MODULE._package_source_roots.cache_clear()


def test_envier_constants_imported_from_installed_package_are_resolved(tmp_path, monkeypatch, isolated_package_roots):
    package = tmp_path / "_ddtrace_internal"
    package.mkdir()
    (package / "names.py").write_text('SETTING = "log_rate"\n')
    monkeypatch.setattr(_MODULE, "_package_source_roots", lambda: (("_ddtrace_internal", package),))

    module = _MODULE.ast.parse(
        textwrap.dedent(
            """
            from _ddtrace_internal.names import SETTING

            class Config(DDConfig):
                __prefix__ = "dd_trace"
                rate = DDConfig.v(int, SETTING, default=1)
            """
        )
    )
    found: set[str] = set()
    _MODULE._scan_envier_module(module, found, {})

    assert found == {"DD_TRACE_LOG_RATE"}


def test_module_path_keeps_non_split_imports_on_repo_root(tmp_path, monkeypatch, isolated_package_roots):
    # Only split-package names resolve inside their installed location; nothing else may leak into
    # the parent directory (typically site-packages).
    site_packages = tmp_path / "site-packages"
    (site_packages / "_ddtrace_internal").mkdir(parents=True)
    (site_packages / "third_party").mkdir()
    (site_packages / "third_party" / "consts.py").write_text('SETTING = "from_site_packages"\n')
    (site_packages / "ddtrace").mkdir()
    (site_packages / "ddtrace" / "stale.py").write_text('SETTING = "from_site_packages"\n')
    monkeypatch.setattr(
        _MODULE, "_package_source_roots", lambda: (("_ddtrace_internal", site_packages / "_ddtrace_internal"),)
    )

    real = _MODULE.REPO_ROOT / "ddtrace" / "real.py"
    real.parent.mkdir(parents=True, exist_ok=True)
    real.write_text('SETTING = "from_repo"\n')

    assert _MODULE._module_path("third_party.consts") is None
    assert _MODULE._module_path("ddtrace.stale") is None
    assert _MODULE._module_path("ddtrace.real") == real


def test_module_path_ignores_stale_copy_in_other_packages_parent(tmp_path, monkeypatch, isolated_package_roots):
    # A split package's location is its own directory; a stale copy sitting in another split
    # package's parent must not shadow the real installed location.
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    (dir_a / "_ddtrace_internal").mkdir(parents=True)
    (dir_a / "_ddtrace_coverage").mkdir()
    (dir_a / "_ddtrace_coverage" / "names.py").write_text('SETTING = "stale"\n')
    (dir_b / "_ddtrace_coverage").mkdir(parents=True)
    (dir_b / "_ddtrace_coverage" / "names.py").write_text('SETTING = "real"\n')
    monkeypatch.setattr(
        _MODULE,
        "_package_source_roots",
        lambda: (
            ("_ddtrace_internal", dir_a / "_ddtrace_internal"),
            ("_ddtrace_coverage", dir_b / "_ddtrace_coverage"),
        ),
    )

    assert _MODULE._module_path("_ddtrace_coverage.names") == dir_b / "_ddtrace_coverage" / "names.py"
    assert _MODULE._string_constants_for_module("_ddtrace_coverage.names") == {"SETTING": "real"}


def test_module_path_top_level_split_package_import_resolves_package_init(
    tmp_path, monkeypatch, isolated_package_roots
):
    # from _ddtrace_internal import SETTING reads the package's __init__.py, not a decoy
    # _ddtrace_internal.py module next to it.
    site_packages = tmp_path / "site-packages"
    package = site_packages / "_ddtrace_internal"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text('SETTING = "top"\n')
    (site_packages / "_ddtrace_internal.py").write_text('SETTING = "decoy"\n')
    monkeypatch.setattr(_MODULE, "_package_source_roots", lambda: (("_ddtrace_internal", package),))

    assert _MODULE._module_path("_ddtrace_internal") == package / "__init__.py"
    assert _MODULE._string_constants_for_module("_ddtrace_internal") == {"SETTING": "top"}


def test_split_packages_cover_error_attribution():
    # A package split out of ddtrace and added only to the attribution list would otherwise
    # silently drop out of the scan.
    from ddtrace._error_attribution import _SPLIT_PACKAGES

    assert set(_MODULE.SPLIT_PACKAGES) >= set(_SPLIT_PACKAGES)

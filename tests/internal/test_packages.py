import pytest

from ddtrace.internal.packages import _third_party_packages
from ddtrace.internal.packages import get_distributions
from ddtrace.internal.utils.cache import cached


@cached()
def _cached_sentinel():
    pass


@pytest.fixture
def packages():
    from ddtrace.internal import packages as _p

    yield _p

    # Clear caches

    _p._reset_installed_distributions()

    for f in _p.__dict__.values():
        try:
            if f.__code__ is _cached_sentinel.__code__:
                f.cache_clear()
        except AttributeError:
            pass


def test_get_distributions():
    """use pkg_resources to validate package names and versions returned by get_distributions()"""
    import pkg_resources

    pkg_resources_ws = {pkg.project_name.lower() for pkg in pkg_resources.working_set}

    importlib_pkgs = set()
    for name, version in get_distributions().items():
        assert version
        # The package name in typing_extensions-4.x.x.dist-info/METADATA is set to `typing_extensions`
        # this is inconsistent with the package name found in pkg_resources. The block below corrects this.
        # The correct package name is typing-extensions.
        # The issue exists in pkgutil-resolve-name package.
        if name == "typing_extensions" and "typing-extensions" in pkg_resources_ws:
            importlib_pkgs.add("typing-extensions")
        elif name == "pkgutil_resolve_name" and "pkgutil-resolve-name" in pkg_resources_ws:
            importlib_pkgs.add("pkgutil-resolve-name")
        elif name == "importlib_metadata" and "importlib-metadata" in pkg_resources_ws:
            importlib_pkgs.add("importlib-metadata")
        elif name == "importlib-metadata" and "importlib_metadata" in pkg_resources_ws:
            importlib_pkgs.add("importlib_metadata")
        elif name == "importlib-resources" and "importlib_resources" in pkg_resources_ws:
            importlib_pkgs.add("importlib_resources")
        elif name == "importlib_resources" and "importlib-resources" in pkg_resources_ws:
            importlib_pkgs.add("importlib-resources")
        elif name == "openfeature-sdk" and "openfeature_sdk" in pkg_resources_ws:
            importlib_pkgs.add("openfeature_sdk")
        elif name == "openfeature_sdk" and "openfeature-sdk" in pkg_resources_ws:
            importlib_pkgs.add("openfeature-sdk")
        else:
            importlib_pkgs.add(name)
        # Fix for last zope namespace changes
        for sub in ["interface", "event"]:
            if f"zope-{sub}" in pkg_resources_ws and f"zope.{sub}" in importlib_pkgs:
                pkg_resources_ws.discard(f"zope-{sub}")
                importlib_pkgs.discard(f"zope.{sub}")
        # Fix for jaraco namespace packages (same normalization issue as zope)
        for sub in ["context", "functools", "classes", "text"]:
            if f"jaraco-{sub}" in pkg_resources_ws and f"jaraco.{sub}" in importlib_pkgs:
                pkg_resources_ws.discard(f"jaraco-{sub}")
                importlib_pkgs.discard(f"jaraco.{sub}")

    # assert that pkg_resources and importlib.metadata return the same packages
    assert pkg_resources_ws == importlib_pkgs


def test_filename_to_package(packages) -> None:
    package = packages.filename_to_package(packages.__file__)
    assert package is None or package.name == "ddtrace"
    package = packages.filename_to_package(pytest.__file__)
    assert package.name == "pytest"

    import httpretty

    package = packages.filename_to_package(httpretty.__file__)
    assert package.name == "httpretty"

    try:
        package = packages.filename_to_package("You may be wondering how I got here even though I am not a file.")
    except Exception:
        pytest.fail("filename_to_package should not raise an exception when given a non-file path")


def test_third_party_packages():
    assert 4000 < len(_third_party_packages()) < 5000

    assert "requests" in _third_party_packages()
    assert "nota3rdparty" not in _third_party_packages()


def test_split_packages_are_not_user_code():
    """Code that moved out of ddtrace into its split packages is still ddtrace code, not user code."""
    from pathlib import Path

    import _ddtrace_internal.codeowners

    from ddtrace.internal.packages import is_third_party
    from ddtrace.internal.packages import is_user_code

    path = Path(_ddtrace_internal.codeowners.__file__)
    assert is_third_party(path)
    assert not is_user_code(path)
    assert not is_user_code(str(path))


def _install_test_distribution(monkeypatch, tmp_path, name):
    monkeypatch.syspath_prepend(str(tmp_path))
    module = tmp_path / "sdk_code.py"
    module.touch()
    dist_info = tmp_path / f"{name.replace('-', '_')}-1.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n")
    (dist_info / "RECORD").write_text(f"{module.name},,\n")
    return module


@pytest.mark.parametrize(
    "name",
    ["ddtrace-native", "ddtrace-native-serverless", "ddtrace-internal", "ddtrace-coverage", "ddtrace-testing"],
)
def test_sdk_split_distributions_are_not_user_code(packages, monkeypatch, tmp_path, name):
    module = _install_test_distribution(monkeypatch, tmp_path, name)

    assert packages.filename_to_package(module) == packages.Distribution(name, "1.0")
    assert not packages.is_user_code(module)
    assert not packages.is_user_code(str(module))


def test_product_can_declare_its_own_distribution(packages, monkeypatch, tmp_path):
    from ddtrace.internal import _package_ownership

    module = _install_test_distribution(monkeypatch, tmp_path, "example-sdk-component")
    monkeypatch.setattr(_package_ownership, "_owned_distributions", frozenset())
    assert packages.is_user_code(str(module))

    _package_ownership.set_owned_distributions(("Example..SDK_Component",))

    assert not packages.is_user_code(str(module))
    assert not packages.is_user_code(module)
    assert not packages.is_third_party(module)

    _package_ownership.set_owned_distributions(())

    assert packages.is_user_code(str(module))


@pytest.mark.subprocess(env={"DD_INSTRUMENTATION_TELEMETRY_ENABLED": "false", "_DD_GLOBAL_TRACER_INIT": "false"})
def test_ownership_declaration_does_not_load_package_discovery():
    import sys

    import ddtrace  # noqa: F401

    assert "ddtrace.internal.packages" not in sys.modules


@pytest.mark.subprocess(
    env={
        "DD_THIRD_PARTY_DETECTION_INCLUDES": "myfancypackage,myotherfancypackage",
        "DD_THIRD_PARTY_DETECTION_EXCLUDES": "requests",
    }
)
def test_third_party_packages_excludes_includes():
    from ddtrace.internal.packages import _third_party_packages

    assert {"myfancypackage", "myotherfancypackage"} < _third_party_packages()
    assert "requests" not in _third_party_packages()


def test_third_party_packages_symlinks(tmp_path):
    """
    Test that a symlink doesn't break our logic of detecting user code.
    """
    import os

    from ddtrace.internal.packages import is_user_code

    # Use pathlib for more pythonic directory creation
    actual_path = tmp_path / "site-packages" / "ddtrace"
    runfiles_path = tmp_path / "test.runfiles" / "site-packages" / "ddtrace"

    # Create directories using pathlib (more pythonic)
    actual_path.mkdir(parents=True)
    runfiles_path.mkdir(parents=True)

    # Assert that the runfiles path is considered user code when symlinked.
    code_file = actual_path / "test.py"
    code_file.write_bytes(b"#")

    symlink_file = runfiles_path / "test.py"
    os.symlink(code_file, symlink_file)

    assert not is_user_code(code_file)
    # Symlinks with `.runfiles` in the path should not be considered user code.
    from pathlib import Path

    p = Path(symlink_file)
    p2 = Path(symlink_file).resolve()
    print(symlink_file, p, p2)

    assert not is_user_code(symlink_file)

    code_file_2 = runfiles_path / "test2.py"
    code_file_2.write_bytes(b"#")

    assert not is_user_code(code_file_2)

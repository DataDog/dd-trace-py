"""Regression checks for ddtrace wheel validation and flavor switching."""

from __future__ import annotations

import argparse
from base64 import urlsafe_b64encode
from hashlib import sha256
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
from types import ModuleType
from zipfile import ZipFile

from packaging.version import Version
import pytest


_VALIDATOR = Path(__file__).resolve().parents[2] / ".gitlab" / "validate-ddtrace-package.py"
_STANDARD = ("ddtrace", "ddtrace-native")
_SERVERLESS = ("ddtrace-serverless", "ddtrace-native-serverless")
_NATIVE_VERSION = "0.2.0"


def _write_fixture_wheel(
    directory: Path, name: str, version: str, files: dict[str, str], requirement: str | None = None
) -> Path:
    stem = f"{name.replace('-', '_')}-{version}"
    info = f"{stem}.dist-info"
    metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
    if requirement is not None:
        metadata += f"Requires-Dist: {requirement}\n"
    contents = {
        **files,
        f"{info}/METADATA": metadata,
        f"{info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    wheel_path = directory / f"{stem}-py3-none-any.whl"
    with ZipFile(wheel_path, "w") as wheel:
        records = []
        for path, content in contents.items():
            data = content.encode()
            wheel.writestr(path, data)
            digest = urlsafe_b64encode(sha256(data).digest()).decode().rstrip("=")
            records.append(f"{path},sha256={digest},{len(data)}\n")
        wheel.writestr(f"{info}/RECORD", "".join(records) + f"{info}/RECORD,,\n")
    return wheel_path


@pytest.fixture(scope="module")
def validator() -> ModuleType:
    spec: importlib.machinery.ModuleSpec | None = importlib.util.spec_from_file_location(
        "_validate_ddtrace_package_under_test", _VALIDATOR
    )
    assert spec is not None and spec.loader is not None
    module: ModuleType = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "flavor,requirement,duplicate,error",
    [
        ("", f"ddtrace-native=={_NATIVE_VERSION}", None, None),
        ("_serverless", f"ddtrace-native-serverless=={_NATIVE_VERSION}", None, None),
        ("_serverless", f"ddtrace-native=={_NATIVE_VERSION}", None, "unconditional dependency"),
        ("", f"ddtrace-native>={_NATIVE_VERSION}", None, "exact pin"),
        ("", "ddtrace-native==0.2.*", None, "exact pin"),
        (
            "",
            f"ddtrace-native=={_NATIVE_VERSION}",
            "ddtrace/internal/native/_threads.cp313-win_amd64.pyd",
            "contains artifacts",
        ),
        (
            "",
            f"ddtrace-native=={_NATIVE_VERSION}",
            "ddtrace/internal/datadog/profiling/libdd_wrapper.cpython-313.so",
            "contains artifacts",
        ),
    ],
)
def test_native_dependency(validator, tmp_path, flavor, requirement, duplicate, error):
    files = {"ddtrace/internal/native/_threads.py": ""}
    if duplicate is not None:
        files[duplicate] = ""
    name = f"ddtrace{flavor.replace('_', '-')}"
    wheel_path = _write_fixture_wheel(tmp_path, name, "4.0.0", files, requirement)

    with ZipFile(wheel_path) as wheel:
        metadata = validator.read_wheel_metadata(wheel, name, Version("4.0.0"))
        if error is None:
            validator.check_native_dependency(wheel, metadata, flavor)
        else:
            with pytest.raises(ValueError, match=error):
                validator.check_native_dependency(wheel, metadata, flavor)


_PROFILING = 'datadog-profiling[native]==0.1.0; sys_platform != "win32"'
_PROFILING_SERVERLESS = 'datadog-profiling[serverless]==0.1.0; sys_platform != "win32"'


@pytest.mark.parametrize(
    "flavor,requirement,duplicate,error",
    [
        ("", _PROFILING, None, None),
        ("_serverless", _PROFILING_SERVERLESS, None, None),
        ("", None, None, "expected a dependency"),
        ("", "datadog-profiling[native]==0.1.0", None, "expected a dependency"),
        ("", 'datadog-profiling==0.1.0; sys_platform != "win32"', None, r"expected datadog-profiling\[native\]"),
        ("", _PROFILING_SERVERLESS, None, r"expected datadog-profiling\[native\]"),
        ("_serverless", _PROFILING, None, r"expected datadog-profiling\[serverless\]"),
        ("", 'datadog-profiling[native]>=0.1.0,<1; sys_platform != "win32"', None, "exact pin"),
        ("", 'datadog-profiling[native]==0.1.*; sys_platform != "win32"', None, "exact pin"),
        ("", _PROFILING, "ddtrace/profiling/collector/_lock.cpython-313-x86_64-linux-gnu.so", "contains artifacts"),
        ("", _PROFILING, "_datadog_profiling/profiler.py", "contains artifacts"),
    ],
)
def test_profiling_dependency(validator, tmp_path, flavor, requirement, duplicate, error):
    files = {"ddtrace/profiling/profiler.py": ""}
    if duplicate is not None:
        files[duplicate] = ""
    name = f"ddtrace{flavor.replace('_', '-')}"
    wheel_path = _write_fixture_wheel(tmp_path, name, "4.0.0", files, requirement)

    with ZipFile(wheel_path) as wheel:
        metadata = validator.read_wheel_metadata(wheel, name, Version("4.0.0"))
        if error is None:
            validator.check_profiling_dependency(wheel, metadata, flavor)
        else:
            with pytest.raises(ValueError, match=error):
                validator.check_profiling_dependency(wheel, metadata, flavor)


_CHECK_INSTALLED_FLAVOR = """\
from importlib import import_module, metadata, util
from pathlib import Path
import sys
import sysconfig

packages = ("ddtrace", "_ddtrace_native")
expected = sys.argv[1:]
installed = {dist.metadata["Name"] for dist in metadata.distributions() if dist.metadata["Name"].startswith("ddtrace")}
assert installed == set(expected), (installed, expected)

if expected:
    records = {name: {path.locate().resolve() for path in metadata.distribution(name).files} for name in expected}
    for package, name in zip(packages, expected):
        module = import_module(package)
        assert module.DISTRIBUTION == name, (module.DISTRIBUTION, name)
        module_path = Path(module.__file__).resolve()
        owners = [candidate for candidate, paths in records.items() if module_path in paths]
        assert owners == [name], (module_path, owners, name)
        missing = [path for path in records[name] if not path.is_file()]
        assert not missing, missing
else:
    for package in packages:
        assert util.find_spec(package) is None, package
        assert not (Path(sysconfig.get_path("purelib")) / package).exists()
"""


def test_switching_flavors_uninstalls_both_pairs_before_installing(tmp_path: Path) -> None:
    # These synthetic pure-Python wheels model shared files and dependency metadata, not native extension loading.
    for tracer, native in (_STANDARD, _SERVERLESS):
        _write_fixture_wheel(
            tmp_path, native, _NATIVE_VERSION, {"_ddtrace_native/__init__.py": f"DISTRIBUTION = {native!r}\n"}
        )
        _write_fixture_wheel(
            tmp_path,
            tracer,
            "4.0.0",
            {"ddtrace/__init__.py": f"import _ddtrace_native\nDISTRIBUTION = {tracer!r}\n"},
            f"{native}=={_NATIVE_VERSION}",
        )

    env_dir = tmp_path / "venv"
    subprocess.run([sys.executable, "-I", "-m", "venv", str(env_dir)], cwd=tmp_path, check=True)
    python = env_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    pip = [str(python), "-I", "-m", "pip", "--isolated", "--disable-pip-version-check"]
    pip_env = {**os.environ, "PIP_CONFIG_FILE": os.devnull}

    for tracer, native in (_STANDARD, _SERVERLESS, _STANDARD):
        subprocess.run(
            [*pip, "install", "--no-index", "--find-links", str(tmp_path), tracer],
            cwd=tmp_path,
            env=pip_env,
            check=True,
        )
        subprocess.run([*pip, "check"], cwd=tmp_path, env=pip_env, check=True)
        subprocess.run([str(python), "-I", "-c", _CHECK_INSTALLED_FLAVOR, tracer, native], cwd=tmp_path, check=True)

        subprocess.run([*pip, "uninstall", "-y", *_STANDARD, *_SERVERLESS], cwd=tmp_path, env=pip_env, check=True)
        subprocess.run([str(python), "-I", "-c", _CHECK_INSTALLED_FLAVOR], cwd=tmp_path, check=True)


@pytest.mark.parametrize(
    "name,metadata,error",
    [
        ("ddtrace", "Name: ddtrace\nVersion: 4.0.0+local.build\n", None),
        ("ddtrace_serverless", "Name: ddtrace-serverless\nVersion: 4.0.0+local-build\n", None),
        ("ddtrace_serverless", "Name: ddtrace\nVersion: 4.0.0+local.build\n", "METADATA Name"),
        ("ddtrace", "Name: ddtrace\nVersion: 4.0.1\n", "METADATA Version"),
        ("ddtrace", "Name: ddtrace\n", "METADATA Version"),
        ("ddtrace", None, "expected one top-level .dist-info/METADATA"),
    ],
)
def test_parse_actual_wheels_validates_metadata(
    validator: ModuleType, tmp_path: Path, name: str, metadata: str | None, error: str | None
) -> None:
    version = "4.0.0+local.build"
    platform = "manylinux2014_aarch64.manylinux_2_17_aarch64"
    wheel_path = tmp_path / f"{name}-{version}-cp312-cp312-{platform}.whl"
    native_name = _SERVERLESS[1] if name == "ddtrace_serverless" else _STANDARD[1]
    profiling = _PROFILING_SERVERLESS if name == "ddtrace_serverless" else _PROFILING
    with ZipFile(wheel_path, "w") as wheel:
        wheel.writestr("ddtrace/__init__.py", "")
        if metadata is not None:
            wheel.writestr(
                f"{name}-{version}.dist-info/METADATA",
                f"{metadata}Requires-Dist: {native_name}=={_NATIVE_VERSION}\nRequires-Dist: {profiling}\n",
            )

    actual, errors, valid_count = validator.parse_actual_wheels(str(tmp_path))
    if error is None:
        assert actual == {(version, "cp312", platform, name.removeprefix("ddtrace"))}
        assert errors == []
        assert valid_count == 1
    else:
        assert actual == set()
        assert len(errors) == 1 and error in errors[0]
        assert valid_count == 0


def test_cp315_requires_linux_and_macos_not_windows(validator: ModuleType) -> None:
    required: list[str] = validator.REQUIRED_PLATFORMS["cp315"]
    assert any("linux" in p for p in required)
    assert "macosx_14_0_arm64" in required
    assert "macosx_14_0_x86_64" in required
    assert "win32" not in required
    assert "win_amd64" not in required

    filtered: list[str] = validator.required_platforms("cp315", validator.BASE_PLATFORMS)
    assert filtered == required
    assert "win32" not in filtered
    assert "win_amd64" not in filtered


def test_macos_smoke_requires_selected_versions(validator: ModuleType) -> None:
    version = "4.0.0"
    full = validator.build_expected_set(version, argparse.Namespace(mode="main"))
    smoke = validator.build_expected_set(version, argparse.Namespace(mode="macos-smoke"))

    required_macos = {
        (version, "cp312", "macosx_14_0_x86_64", ""),
        (version, "cp310", "macosx_14_0_arm64", ""),
        (version, "cp312", "macosx_14_0_arm64", ""),
        (version, "cp314", "macosx_14_0_arm64", ""),
    }
    assert {wheel for wheel in full if wheel[2].startswith("macosx_")} == {
        (version, python_tag, platform, "")
        for python_tag in ("cp39", "cp310", "cp311", "cp312", "cp313", "cp314", "cp315")
        for platform in ("macosx_14_0_x86_64", "macosx_14_0_arm64")
    }
    assert smoke == {wheel for wheel in full if not wheel[2].startswith("macosx_")} | required_macos

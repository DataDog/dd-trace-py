"""Regression checks for .gitlab/validate-ddtrace-package.py."""

from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
from pathlib import Path
from types import ModuleType
from zipfile import ZipFile

import pytest


_VALIDATOR = Path(__file__).resolve().parents[2] / ".gitlab" / "validate-ddtrace-package.py"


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
    with ZipFile(wheel_path, "w") as wheel:
        wheel.writestr("ddtrace/__init__.py", "")
        if metadata is not None:
            wheel.writestr(f"{name}-{version}.dist-info/METADATA", metadata)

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

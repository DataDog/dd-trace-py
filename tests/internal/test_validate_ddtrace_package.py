"""Regression checks for .gitlab/validate-ddtrace-package.py expected platforms."""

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
    "flavor,requirement,duplicate,error",
    [
        ("", "ddtrace-native==0.1.0", None, None),
        ("_serverless", "ddtrace-native-serverless==0.1.0", None, None),
        ("_serverless", "ddtrace-native==0.1.0", None, "unconditional dependency"),
        ("", "ddtrace-native>=0.1.0", None, "exact pin"),
        ("", "ddtrace-native==0.1.*", None, "exact pin"),
        ("", "ddtrace-native==0.1.0", "ddtrace/internal/native/_threads.cp313-win_amd64.pyd", "contains artifacts"),
        (
            "",
            "ddtrace-native==0.1.0",
            "ddtrace/internal/datadog/profiling/libdd_wrapper.cpython-313.so",
            "contains artifacts",
        ),
    ],
)
def test_native_dependency(validator, tmp_path, flavor, requirement, duplicate, error):
    wheel_path = tmp_path / "ddtrace.whl"
    with ZipFile(wheel_path, "w") as wheel:
        wheel.writestr("ddtrace-4.0.0.dist-info/METADATA", f"Requires-Dist: {requirement}\n")
        wheel.writestr("ddtrace/internal/native/_threads.py", "")
        if duplicate is not None:
            wheel.writestr(duplicate, "")

    if error is None:
        validator.check_native_dependency(wheel_path, flavor)
    else:
        with pytest.raises(ValueError, match=error):
            validator.check_native_dependency(wheel_path, flavor)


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

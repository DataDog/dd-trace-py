"""CMake selection and legacy build requirements in setup.py."""

import ast
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


def _setup(cmake, system_path, version, platform="linux"):
    # Evaluate the actual setup_requires argument without configuring native extensions.
    path = Path(__file__).resolve().parents[2] / "setup.py"
    tree = ast.parse(path.read_text())
    requires = next(
        node.value for node in ast.walk(tree) if isinstance(node, ast.keyword) and node.arg == "setup_requires"
    )
    tree.body = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in ("get_cmake_command", "use_system_cmake")
    ]
    probe = Mock(side_effect=[version])
    namespace = {
        "Path": Path,
        "sys": SimpleNamespace(platform=platform),
        "cmake": cmake,
        "re": re,
        "shutil": SimpleNamespace(which=lambda name: system_path),
        "subprocess": Mock(wraps=subprocess, check_output=probe, SubprocessError=subprocess.SubprocessError),
    }
    exec(compile(tree, str(path), "exec"), namespace)  # noqa: S102
    requirements = eval(compile(ast.Expression(requires), str(path), "eval"), namespace)  # noqa: S307
    return namespace["get_cmake_command"], requirements, probe


@pytest.mark.parametrize("cmake", [None, SimpleNamespace()], ids=["absent", "namespace"])
@pytest.mark.parametrize(
    "version",
    [
        b"cmake version 3.24.2\n",
        b"cmake version 3.27.9\n\nCMake suite",
        b"cmake version 3.28.0",
        b"cmake version 3.28.3",
        b"cmake version 3.31.7",
    ],
)
def test_system_cmake(cmake, version, tmp_path):
    system = tmp_path / "cmake"
    command, requirements, probe = _setup(cmake, str(system), version)
    assert command() == system.resolve()
    probe.assert_called_once()
    assert requirements == ["cython", "patchelf>=0.17.0.0; sys_platform == 'linux'"]


@pytest.mark.parametrize(
    "version",
    [
        b"cmake version 3.24.1",
        b"cmake version 4.0.0",
        b"invalid",
        OSError(),
        subprocess.CalledProcessError(1, "cmake"),
        subprocess.TimeoutExpired("cmake", 5),
    ],
)
def test_unusable_system_cmake(version):
    _, requirements, _ = _setup(None, "/usr/bin/cmake", version)
    assert "cmake>=3.24.2,<3.28" in requirements


def test_missing_cmake():
    command, requirements, probe = _setup(None, None, None)
    assert "cmake>=3.24.2,<3.28" in requirements
    probe.assert_not_called()
    with pytest.raises(OSError, match="cmake not found"):
        command()


def test_bundled_cmake(tmp_path):
    command, requirements, probe = _setup(SimpleNamespace(CMAKE_BIN_DIR=tmp_path), "/usr/bin/cmake", None)
    assert command() == (tmp_path / "cmake").resolve()
    assert "cmake>=3.24.2,<3.28" in requirements
    probe.assert_not_called()


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_non_linux_keeps_cmake_cap(platform):
    _, requirements, _ = _setup(None, "/usr/bin/cmake", b"cmake version 3.28.3", platform)
    assert "cmake>=3.24.2,<3.28" in requirements

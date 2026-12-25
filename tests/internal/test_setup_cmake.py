"""CMake selection and legacy build requirements in setup.py."""

import ast
import importlib
from importlib.machinery import PathFinder
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace
import typing as t
from unittest.mock import Mock

import pytest


@pytest.fixture
def check_sys_path():
    original = sys.path
    entries = original.copy()
    yield
    assert sys.path is original
    assert sys.path == entries


@pytest.fixture(autouse=True)
def isolate_cmake(check_sys_path, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "path", [str(tmp_path)])
    monkeypatch.setitem(sys.modules, "cmake", None)
    del sys.modules["cmake"]


def _activate_wheel(tmp_path, monkeypatch):
    package = tmp_path / "wheel" / "cmake"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("from pathlib import Path\nCMAKE_BIN_DIR = Path(__file__).parent / 'bin'\n")
    monkeypatch.setattr(sys, "path", [str(package.parent), *sys.path])
    return package / "bin" / "cmake"


def _setup(system_path, version, platform="linux"):
    # Evaluate the actual setup_requires argument without configuring native extensions.
    path = Path(__file__).resolve().parents[2] / "setup.py"
    tree = ast.parse(path.read_text())
    requires = next(
        node.value for node in ast.walk(tree) if isinstance(node, ast.keyword) and node.arg == "setup_requires"
    )
    tree.body = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name in ("_bundled_cmake", "get_cmake_command", "use_system_cmake")
    ]
    probe = Mock(side_effect=[version])
    namespace = {
        "Path": Path,
        "sys": SimpleNamespace(platform=platform, modules=sys.modules),
        "importlib": importlib,
        "PathFinder": PathFinder,
        "t": t,
        "re": re,
        "shutil": SimpleNamespace(which=lambda name: system_path),
        "subprocess": Mock(wraps=subprocess, check_output=probe, SubprocessError=subprocess.SubprocessError),
    }
    exec(compile(tree, str(path), "exec"), namespace)  # noqa: S102
    requirements = eval(compile(ast.Expression(requires), str(path), "eval"), namespace)  # noqa: S307
    return namespace["get_cmake_command"], requirements, probe


@pytest.mark.parametrize("cached_namespace", [False, True])
def test_cmake_activated_after_setup_requires(tmp_path, monkeypatch, cached_namespace):
    if cached_namespace:
        (tmp_path / "cmake").mkdir()
        importlib.import_module("cmake")
    command, requirements, probe = _setup("/usr/bin/cmake", b"cmake version 3.16.3")
    assert "cmake>=3.24.2,<3.28" in requirements

    # Legacy setuptools activates the resolved distribution in the same interpreter.
    bundled = _activate_wheel(tmp_path, monkeypatch)
    assert command() == bundled
    probe.assert_called_once()


@pytest.mark.parametrize("namespace", [False, True], ids=["absent", "namespace"])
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
def test_system_cmake(namespace, version, tmp_path):
    if namespace:
        (tmp_path / "cmake").mkdir()
    system = tmp_path / "bin" / "cmake"
    command, requirements, probe = _setup(str(system), version)
    assert command() == system
    probe.assert_called_once()
    assert requirements == ["cython", "patchelf>=0.17.0.0; sys_platform == 'linux'"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux launcher dispatch")
def test_system_cmake_preserves_launcher_name(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    launcher = tmp_path / "launcher"
    launcher.touch()
    cmake = tmp_path / "cmake"
    cmake.symlink_to(launcher)
    command, requirements, probe = _setup("./cmake", b"cmake version 3.28.3")
    assert probe.call_args.args[0] == ["./cmake", "--version"]
    assert "cmake>=3.24.2,<3.28" not in requirements
    assert command() == cmake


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
    _, requirements, _ = _setup("/usr/bin/cmake", version)
    assert "cmake>=3.24.2,<3.28" in requirements


def test_missing_cmake():
    command, requirements, probe = _setup(None, None)
    assert "cmake>=3.24.2,<3.28" in requirements
    probe.assert_not_called()
    with pytest.raises(OSError, match="cmake not found"):
        command()


def test_bundled_cmake(tmp_path, monkeypatch):
    bundled = _activate_wheel(tmp_path, monkeypatch)
    command, requirements, probe = _setup("/usr/bin/cmake", None)
    assert command() == bundled
    assert "cmake>=3.24.2,<3.28" in requirements
    probe.assert_not_called()


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_non_linux_keeps_cmake_cap(platform):
    _, requirements, _ = _setup("/usr/bin/cmake", b"cmake version 3.28.3", platform)
    assert "cmake>=3.24.2,<3.28" in requirements

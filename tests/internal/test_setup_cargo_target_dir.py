"""Unit tests for how setup.py picks the cargo target dir for the native build."""

import ast
import os
from pathlib import Path
import sys
import typing as t

import pytest


NATIVE_CRATE: Path = Path("/repo/src/native")
MM: str = f"{sys.version_info.major}.{sys.version_info.minor}"


@pytest.fixture
def resolve(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> t.Callable[[], Path]:
    # Load the real function without running setup.py's native build configuration.
    setup_path: Path = Path(__file__).resolve().parents[2] / "setup.py"
    tree: ast.Module = ast.parse(setup_path.read_text())
    tree.body = [
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_resolve_cargo_target_dir"
    ]
    assert tree.body, "_resolve_cargo_target_dir not found in setup.py"
    namespace: dict[str, t.Any] = {"os": os, "sys": sys, "Path": Path, "t": t, "NATIVE_CRATE": NATIVE_CRATE}
    exec(compile(tree, str(setup_path), "exec"), namespace)  # noqa: S102

    monkeypatch.delenv("_DD_NATIVE_CARGO_TARGET_DIR", raising=False)
    monkeypatch.delenv("DD_NATIVE_SHARED_TARGET", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    resolver: t.Callable[[], Path] = namespace["_resolve_cargo_target_dir"]
    return resolver


def test_default_is_in_repo(resolve: t.Callable[[], Path]) -> None:
    assert resolve() == NATIVE_CRATE / f"target{MM}"


@pytest.mark.parametrize("value", ["0", "false", "off", "no", ""])
def test_falsy_shared_flag_keeps_in_repo_default(
    resolve: t.Callable[[], Path], monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("DD_NATIVE_SHARED_TARGET", value)
    assert resolve() == NATIVE_CRATE / f"target{MM}"


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on"])
def test_shared_flag_uses_home_cache(
    resolve: t.Callable[[], Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str
) -> None:
    monkeypatch.setenv("DD_NATIVE_SHARED_TARGET", value)
    monkeypatch.setattr(sys, "abiflags", "", raising=False)
    assert resolve() == tmp_path / ".cache" / "dd-native" / f"target{MM}"


def test_shared_flag_separates_free_threaded(
    resolve: t.Callable[[], Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("DD_NATIVE_SHARED_TARGET", "1")
    monkeypatch.setattr(sys, "abiflags", "t", raising=False)
    assert resolve() == tmp_path / ".cache" / "dd-native" / f"target{MM}t"


def test_explicit_dir_wins_over_shared_flag(
    resolve: t.Callable[[], Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    explicit: Path = tmp_path / "explicit"
    monkeypatch.setenv("DD_NATIVE_SHARED_TARGET", "1")
    monkeypatch.setenv("_DD_NATIVE_CARGO_TARGET_DIR", str(explicit))
    assert resolve() == explicit

"""Build helpers and the session's sweep contract, without Docker."""

from __future__ import annotations

import json
import subprocess

from perf_explorer import build
from perf_explorer import session as session_mod
import pytest


def test_container_paths_are_relative_to_the_mounted_tree(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    assert build.container_path(tmp_path, "a/b/w.whl") == "/src/a/b/w.whl"
    assert build.container_path(tmp_path, "a/b/w.whl", "/refs/x") == "/refs/x/a/b/w.whl"


def _native_tree(path, lock="lock-1"):
    native = path / "src" / "native"
    native.mkdir(parents=True)
    (native / "Cargo.lock").write_text(lock)
    (native / "Cargo.toml").write_text("[package]\n")
    return path


def test_cargo_target_is_shared_only_by_trees_with_the_same_lockfile(tmp_path):
    a = _native_tree(tmp_path / "a")
    b = _native_tree(tmp_path / "b")
    c = _native_tree(tmp_path / "c", lock="lock-2")
    assert build.cargo_target_key(a) == build.cargo_target_key(b)
    assert build.cargo_target_key(a) != build.cargo_target_key(c)


def test_wheel_builds_mount_each_tree_at_its_own_path_with_the_shared_cargo_cache(tmp_path, monkeypatch):
    tree = _native_tree(tmp_path / "refs" / "abc123")
    cache = tmp_path / "cargo"
    out = tree / "out"
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        (out / "ddtrace-1.0-cp312-linux_aarch64.whl").write_bytes(b"")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(build.subprocess, "run", fake_run)
    build.build_wheel(tree, out, "image", tmp_path / "build.log", cargo_cache=cache)
    cmd = seen["cmd"]
    target = cache / "target" / build.cargo_target_key(tree)
    assert f"{tree.resolve()}:/refs/abc123/" in cmd
    # Mounted at setup.py's default target directory, where FindLibNative.cmake reads the headers.
    assert f"{target.resolve()}:/refs/abc123/src/native/target{build.IMAGE_PYTHON}" in cmd
    assert not any("_DD_NATIVE_CARGO_TARGET_DIR" in arg for arg in cmd)
    assert f"{(cache / 'registry').resolve()}:/root/.cargo/registry" in cmd
    assert f"{(cache / 'git').resolve()}:/root/.cargo/git" in cmd
    assert cmd[-1] == "/refs/abc123/"
    assert not any(arg.startswith("/src") or ":/src" in arg for arg in cmd)


def test_resolved_build_dependencies_come_from_pip_install_lines(tmp_path):
    log = tmp_path / "build.log"
    log.write_text("noise\n  Successfully installed cmake-3.27.9 cython-3.3.2 setuptools-rust-1.14.0\nmore noise\n")
    resolved = build._resolved_build_dependencies(log)
    assert resolved == {"cmake": "3.27.9", "cython": "3.3.2", "setuptools-rust": "1.14.0"}


def test_unknown_refs_fail_before_any_build(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    with pytest.raises(build.BuildError, match="unknown git ref"):
        build.build_ref(tmp_path, "x", "no-such-ref", image="unused")


def test_sweep_returns_results_per_spec_and_build(tmp_path):
    s = object.__new__(session_mod.Session)
    s.dir, s.started, s.sweeps = tmp_path, True, 0
    s.labels = {"baseline": "a", "candidate": "b"}
    seen = {}

    def fake_exec(*args, timeout=None):
        specs = list(args[args.index("--specs") + 1 :])
        seen["pythons"] = args[args.index("--python") + 1 : args.index("--specs")]
        out = {f"{side}:{p}": {"process_means": [i], "memory": [], "volume": None, "loops": 1}
               for i, p in enumerate(specs) for side in ("baseline", "candidate")}  # fmt: skip
        return subprocess.CompletedProcess(args, 0, json.dumps({"specs": out}), "")

    s._exec = fake_exec
    results = s.sweep([{}, {"db_queries": 40}], rounds=2)
    assert [r["baseline"]["process_means"] for r in results] == [[0], [1]]
    assert set(results[0]) == {"baseline", "candidate"}
    assert seen["pythons"] == ("baseline=/opt/explorer/a/bin/python", "candidate=/opt/explorer/b/bin/python")
    with pytest.raises(session_mod.SessionError, match="invalid spec 0"):
        s.sweep([{"db_queries": -1}])

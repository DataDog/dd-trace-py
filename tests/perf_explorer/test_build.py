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

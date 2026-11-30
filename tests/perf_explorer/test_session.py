"""Session cleanup when start() fails, without Docker."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

from perf_explorer import session as session_mod
import pytest


def _bare_session(tmp_path, monkeypatch, verify_error):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(session_mod.subprocess, "run", fake_run)
    s = object.__new__(session_mod.Session)
    s.root = tmp_path
    s.dir = tmp_path / "session"
    s.container = "perf-explorer-test"
    s.image = "image"
    s.started = False
    s.labels = {"baseline": "a", "candidate": "b"}
    s.wheels = {"baseline": tmp_path / "a.whl", "candidate": tmp_path / "b.whl"}
    s.manifests = {"baseline": {}, "candidate": {}}
    s.markers = {}

    def fail_verify():
        raise verify_error

    s._verify_builds = fail_verify
    return s, calls


@pytest.mark.parametrize("error", [session_mod.SessionError("bad marker"), KeyboardInterrupt()])
def test_container_is_removed_when_verification_fails(tmp_path, monkeypatch, error):
    s, calls = _bare_session(tmp_path, monkeypatch, error)
    with pytest.raises(type(error)):
        s.start()
    assert ["docker", "rm", "-f", "perf-explorer-test"] in calls
    assert not s.started


def test_container_is_removed_when_a_wheel_install_fails(tmp_path, monkeypatch):
    s, calls = _bare_session(tmp_path, monkeypatch, AssertionError("not reached"))

    def failing_exec(*args, **kwargs):
        return subprocess.CompletedProcess(args, 1, "", "pip failed")

    s._exec = failing_exec
    with pytest.raises(session_mod.SessionError, match="installing the baseline wheel failed"):
        s.start()
    assert ["docker", "rm", "-f", "perf-explorer-test"] in calls

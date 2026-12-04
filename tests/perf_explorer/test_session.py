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
    s.installs = {}
    s.requirements = ()

    def fail_verify():
        raise verify_error

    s._verify_installs = fail_verify
    return s, calls


@pytest.mark.parametrize("error", [session_mod.SessionError("wrong install"), KeyboardInterrupt()])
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


def test_target_requirements_are_installed_with_each_wheel(tmp_path, monkeypatch):
    s, _ = _bare_session(tmp_path, monkeypatch, RuntimeError("stop after install"))
    s.requirements = ("flask==3.1.0", "fakeredis==2.26.2")
    commands = []

    def recording_exec(*args, **kwargs):
        commands.append(args[-1])
        return subprocess.CompletedProcess(args, 0, "", "")

    s._exec = recording_exec
    with pytest.raises(RuntimeError, match="stop after install"):
        s.start()
    assert len(commands) == 2
    assert all(c.endswith("flask==3.1.0 fakeredis==2.26.2") for c in commands)


def test_one_build_installs_only_the_baseline(tmp_path, monkeypatch):
    s, _ = _bare_session(tmp_path, monkeypatch, RuntimeError("stop after install"))
    s.labels = {"baseline": "a"}
    commands = []

    def recording_exec(*args, **kwargs):
        commands.append(args[-1])
        return subprocess.CompletedProcess(args, 0, "", "")

    s._exec = recording_exec
    with pytest.raises(RuntimeError):
        s.start()
    assert len(commands) == 1 and "/opt/explorer/a" in commands[0]


def test_sessions_hold_one_or_two_builds(tmp_path):
    with pytest.raises(session_mod.SessionError, match="one or two builds"):
        session_mod.Session(tmp_path, ["a", "b", "c"], image="unused")

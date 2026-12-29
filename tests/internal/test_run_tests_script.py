"""Tests for the multi-environment loop in scripts/run-tests."""

from __future__ import annotations

from importlib.machinery import SourceFileLoader
import importlib.util
import io
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import types
from unittest import mock

import pytest


_SCRIPT_PATH = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "run-tests"
_DDTEST_PATH = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "ddtest"


@pytest.fixture(scope="module")
def run_tests_mod():
    # The script reads every suitespec file at import time. The loop under test does not use the suite tables.
    suitespec = types.ModuleType("tests.suitespec")
    vars(suitespec).update(
        TestEnvironment=object,
        TestRun=object,
        get_patterns=lambda suite: set(),
        get_suites=lambda: {},
        get_test_environments=lambda nightly=False: {},
    )

    loader = SourceFileLoader("run_tests_script", str(_SCRIPT_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    original_path = list(sys.path)
    # The script sets COMPOSE_PROJECT_NAME at import time. Restore os.environ so that other tests do not see it.
    with mock.patch.dict(sys.modules, {"tests.suitespec": suitespec, spec.name: module}), mock.patch.dict(os.environ):
        loader.exec_module(module)
        try:
            yield module
        finally:
            sys.path[:] = original_path


def _environment(name: str):
    return types.SimpleNamespace(hash=name, python="3.12", runs=(types.SimpleNamespace(environment={}),))


@pytest.fixture
def runner(run_tests_mod, monkeypatch):
    monkeypatch.setattr(run_tests_mod.os, "environ", {"GITLAB_CI": "true"})
    instance = run_tests_mod.TestRunner()
    instance._prepare_environment = mock.Mock(side_effect=lambda environment, **kwargs: environment.hash)
    instance._command_environment = mock.Mock(return_value={})
    instance._build_environment = mock.Mock(return_value=False)
    instance._test_command = mock.Mock(side_effect=lambda environment, *args: ["run", environment.hash])
    return instance


def _run(runner, run_tests_mod, monkeypatch, environments, exit_codes):
    executed = []

    def fake_run(command, **kwargs):
        executed.append(command[1])
        return subprocess.CompletedProcess(command, exit_codes[command[1]])

    monkeypatch.setattr(run_tests_mod.subprocess, "run", fake_run)
    return runner._run_environments(environments, {}, ["--", "--ddtrace"], rebuild=False), executed


def test_each_environment_announces_itself_before_it_is_prepared(runner, run_tests_mod, monkeypatch, capsys):
    ok, executed = _run(
        runner,
        run_tests_mod,
        monkeypatch,
        [_environment("aaa"), _environment("bbb")],
        {"aaa": 0, "bbb": 0},
    )

    out = capsys.readouterr().out
    assert ok
    assert executed == ["aaa", "bbb"]
    assert out.index("Running test environment: aaa") < out.index("Preparing test environment aaa")
    assert out.index("Running test environment: bbb") < out.index("Preparing test environment bbb")


def test_first_failing_environment_stops_the_run(runner, run_tests_mod, monkeypatch, capsys):
    ok, executed = _run(
        runner,
        run_tests_mod,
        monkeypatch,
        [_environment("aaa"), _environment("bbb"), _environment("ccc")],
        {"aaa": 0, "bbb": 3, "ccc": 0},
    )

    out = capsys.readouterr().out
    assert not ok
    assert executed == ["aaa", "bbb"]
    assert "Running test environment: ccc" not in out


class _FlushRecorder(io.StringIO):
    def __init__(self):
        super().__init__()
        self.flushed = ""

    def flush(self):
        super().flush()
        self.flushed = self.getvalue()


def test_environment_announcement_is_flushed_before_the_environment_runs(runner, run_tests_mod, monkeypatch):
    # The test commands write straight to the job log, so an unflushed announcement lands after their output.
    stdout = _FlushRecorder()
    monkeypatch.setattr(sys, "stdout", stdout)
    flushed_at_run = []

    def fake_run(command, **kwargs):
        flushed_at_run.append(stdout.flushed)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(run_tests_mod.subprocess, "run", fake_run)
    assert runner._run_environments([_environment("aaa")], {}, ["--", "--ddtrace"], rebuild=False)

    assert "Running test environment: aaa" in flushed_at_run[0]


def test_resolve_docker_host_respects_existing_docker_host(run_tests_mod, monkeypatch):
    monkeypatch.setattr(run_tests_mod.platform, "system", lambda: "Darwin")
    assert run_tests_mod._resolve_docker_host({"DOCKER_HOST": "unix:///custom/docker.sock"}) is None


def test_resolve_docker_host_noop_on_linux(run_tests_mod, monkeypatch):
    monkeypatch.setattr(run_tests_mod.platform, "system", lambda: "Linux")
    assert run_tests_mod._resolve_docker_host({}) is None


def test_resolve_docker_host_detects_colima_on_macos(run_tests_mod, monkeypatch, tmp_path):
    colima_sock = tmp_path / ".colima" / "default" / "docker.sock"
    colima_sock.parent.mkdir(parents=True)

    monkeypatch.setattr(run_tests_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(run_tests_mod.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(run_tests_mod, "_docker_context_name", lambda env: "default")
    monkeypatch.setattr(run_tests_mod, "_socket_connectable", lambda path: path == colima_sock)

    assert run_tests_mod._resolve_docker_host({}) == f"unix://{colima_sock}"


def test_resolve_docker_host_does_not_hijack_live_default_socket(run_tests_mod, monkeypatch, tmp_path):
    colima_sock = tmp_path / ".colima" / "default" / "docker.sock"
    colima_sock.parent.mkdir(parents=True)

    monkeypatch.setattr(run_tests_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(run_tests_mod.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(run_tests_mod, "_docker_context_name", lambda env: "default")
    monkeypatch.setattr(run_tests_mod, "_socket_connectable", lambda path: path == pathlib.Path("/var/run/docker.sock"))

    assert run_tests_mod._resolve_docker_host({}) is None


def test_resolve_docker_host_honors_named_colima_context(run_tests_mod, monkeypatch, tmp_path):
    profile_sock = tmp_path / ".colima" / "work" / "docker.sock"
    profile_sock.parent.mkdir(parents=True)

    monkeypatch.setattr(run_tests_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(run_tests_mod.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(run_tests_mod, "_docker_context_name", lambda env: "colima-work")
    monkeypatch.setattr(run_tests_mod, "_docker_context_endpoint", lambda ctx, env: f"unix://{profile_sock}")
    monkeypatch.setattr(run_tests_mod, "_is_socket", lambda path: path == profile_sock)

    assert run_tests_mod._resolve_docker_host({}) == f"unix://{profile_sock}"


def test_resolve_docker_host_uses_colima_context_endpoint_with_custom_colima_home(run_tests_mod, monkeypatch, tmp_path):
    stale_sock = tmp_path / ".colima" / "default" / "docker.sock"
    stale_sock.parent.mkdir(parents=True)
    custom_sock = tmp_path / "custom-colima" / "default" / "docker.sock"
    custom_sock.parent.mkdir(parents=True)

    monkeypatch.setattr(run_tests_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(run_tests_mod.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(run_tests_mod, "_docker_context_name", lambda env: "colima")
    monkeypatch.setattr(run_tests_mod, "_docker_context_endpoint", lambda ctx, env: f"unix://{custom_sock}")
    monkeypatch.setattr(run_tests_mod, "_is_socket", lambda path: path in (stale_sock, custom_sock))

    assert run_tests_mod._resolve_docker_host({}) == f"unix://{custom_sock}"

    # When the custom context's socket is stopped/absent, do not fall back to the stale ~/.colima socket.
    monkeypatch.setattr(run_tests_mod, "_is_socket", lambda path: path == stale_sock)
    assert run_tests_mod._resolve_docker_host({}) is None


@pytest.mark.parametrize("endpoint", ["tcp://127.0.0.1:2375", "ssh://colima-host", "unix://", "", None])
def test_resolve_docker_host_preserves_non_unix_or_missing_colima_context_endpoint(
    run_tests_mod, monkeypatch, tmp_path, endpoint
):
    stale_sock = tmp_path / ".colima" / "default" / "docker.sock"
    stale_sock.parent.mkdir(parents=True)

    monkeypatch.setattr(run_tests_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(run_tests_mod.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(run_tests_mod, "_docker_context_name", lambda env: "colima")
    monkeypatch.setattr(run_tests_mod, "_docker_context_endpoint", lambda ctx, env: endpoint)
    monkeypatch.setattr(run_tests_mod, "_is_socket", lambda path: path == stale_sock)
    monkeypatch.setattr(run_tests_mod, "_socket_connectable", lambda path: path == stale_sock)

    assert run_tests_mod._resolve_docker_host({}) is None


def test_resolve_docker_host_does_not_fallback_when_named_colima_profile_is_stopped(
    run_tests_mod, monkeypatch, tmp_path
):
    default_sock = tmp_path / ".colima" / "default" / "docker.sock"
    default_sock.parent.mkdir(parents=True)
    work_sock = tmp_path / ".colima" / "work" / "docker.sock"

    monkeypatch.setattr(run_tests_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(run_tests_mod.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(run_tests_mod, "_docker_context_name", lambda env: "colima-work")
    monkeypatch.setattr(run_tests_mod, "_docker_context_endpoint", lambda ctx, env: f"unix://{work_sock}")
    monkeypatch.setattr(run_tests_mod, "_is_socket", lambda path: path == default_sock)
    monkeypatch.setattr(run_tests_mod, "_socket_connectable", lambda path: path == default_sock)

    assert run_tests_mod._resolve_docker_host({}) is None


def test_resolve_docker_host_scans_custom_colima_home(run_tests_mod, monkeypatch, tmp_path):
    custom_home = tmp_path / "custom-colima"
    custom_sock = custom_home / "default" / "docker.sock"
    custom_sock.parent.mkdir(parents=True)

    monkeypatch.setattr(run_tests_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(run_tests_mod.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(run_tests_mod, "_docker_context_name", lambda env: "default")
    monkeypatch.setattr(run_tests_mod, "_socket_connectable", lambda path: path == custom_sock)

    assert run_tests_mod._resolve_docker_host({"COLIMA_HOME": str(custom_home)}) == f"unix://{custom_sock}"


def test_docker_context_endpoint_queries_docker_inspect(run_tests_mod, monkeypatch):
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs["env"]
        return subprocess.CompletedProcess(cmd, 0, stdout="unix:///custom/colima/work/docker.sock\n")

    monkeypatch.setattr(run_tests_mod.shutil, "which", lambda name: "/usr/local/bin/docker")
    monkeypatch.setattr(run_tests_mod.subprocess, "run", fake_run)

    env = {"DOCKER_CONFIG": "/tmp/docker-cfg"}
    assert run_tests_mod._docker_context_endpoint("colima-work", env) == "unix:///custom/colima/work/docker.sock"
    assert captured["cmd"] == [
        "docker",
        "context",
        "inspect",
        "--format",
        "{{with .Endpoints.docker}}{{.Host}}{{end}}",
        "--",
        "colima-work",
    ]
    assert captured["env"] == env

    monkeypatch.setattr(
        run_tests_mod.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 1, stdout=""),
    )
    assert run_tests_mod._docker_context_endpoint("colima-work", env) is None

    monkeypatch.setattr(
        run_tests_mod.subprocess,
        "run",
        mock.Mock(side_effect=subprocess.TimeoutExpired(["docker"], 3)),
    )
    assert run_tests_mod._docker_context_endpoint("colima-work", env) is None


def _run_ddtest_with_stub_docker(tmp_dir: pathlib.Path, *, ctx: str, endpoint: str | None, extra_env=None) -> str:
    bin_dir = tmp_dir / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake_git_dir = tmp_dir / "repo" / ".git"
    fake_git_dir.mkdir(parents=True, exist_ok=True)

    git_stub = bin_dir / "git"
    git_stub.write_text(f"#!/usr/bin/env bash\nprintf '%s\\n' '{fake_git_dir}'\n")
    git_stub.chmod(0o755)

    uname_stub = bin_dir / "uname"
    uname_stub.write_text("#!/usr/bin/env bash\necho Darwin\n")
    uname_stub.chmod(0o755)

    curl_stub = bin_dir / "curl"
    curl_stub.write_text("#!/usr/bin/env bash\nexit 1\n")
    curl_stub.chmod(0o755)

    inspect_body = f"printf '%s\\n' '{endpoint}'" if endpoint is not None else "exit 1"
    docker_stub = bin_dir / "docker"
    docker_stub.write_text(
        "#!/usr/bin/env bash\n"
        'if [ "$1" = "context" ] && [ "$2" = "show" ]; then\n'
        f"    printf '%s\\n' '{ctx}'\n"
        "    exit 0\n"
        "fi\n"
        'if [ "$1" = "context" ] && [ "$2" = "inspect" ]; then\n'
        f"    {inspect_body}\n"
        "    exit 0\n"
        "fi\n"
        'if [ "$1" = "compose" ]; then\n'
        '    printf "DOCKER_HOST=%s\\n" "${DOCKER_HOST:-}"\n'
        "    exit 0\n"
        "fi\n"
        "exit 1\n"
    )
    docker_stub.chmod(0o755)

    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "HOME": str(tmp_dir / "home"),
        "USER": os.environ.get("USER", "bits"),
        "DD_TEST_CACHE_DIR": str(tmp_dir / "cache"),
        "COMPOSE_PROJECT_NAME": "ddtest-unit",
    }
    if extra_env:
        env.update(extra_env)

    result = subprocess.run(
        ["bash", str(_DDTEST_PATH), "true"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"ddtest failed (rc={result.returncode}): stdout={result.stdout!r} stderr={result.stderr!r}"
    )
    for line in result.stdout.splitlines():
        if line.startswith("DOCKER_HOST="):
            return line.split("=", 1)[1]
    raise AssertionError(f"DOCKER_HOST marker missing from ddtest output: {result.stdout!r} / {result.stderr!r}")


def _short_socket_tempdir():
    # Darwin's sockaddr_un.sun_path limit is 104 bytes; /var/folders/.../T/ can exceed it with nested socket paths.
    root = "/tmp" if pathlib.Path("/tmp").is_dir() else None
    return tempfile.TemporaryDirectory(prefix="dt-", dir=root)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX") or os.geteuid() == 0, reason="requires non-root POSIX AF_UNIX")
def test_ddtest_preserves_selected_colima_context_endpoint():
    with _short_socket_tempdir() as raw_tmp:
        tmp_dir = pathlib.Path(raw_tmp)
        stale_sock_path = tmp_dir / "home" / ".colima" / "default" / "docker.sock"
        custom_sock_path = tmp_dir / "colima" / "default" / "docker.sock"
        stale_sock_path.parent.mkdir(parents=True)
        custom_sock_path.parent.mkdir(parents=True)

        stale_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        custom_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            stale_sock.bind(str(stale_sock_path))
            custom_sock.bind(str(custom_sock_path))

            # Uses configured endpoint from docker context inspect, not ~/.colima.
            assert (
                _run_ddtest_with_stub_docker(tmp_dir, ctx="colima", endpoint=f"unix://{custom_sock_path}")
                == f"unix://{custom_sock_path}"
            )

            # Non-unix or failed inspect leaves DOCKER_HOST unset instead of overriding with ~/.colima.
            assert _run_ddtest_with_stub_docker(tmp_dir, ctx="colima", endpoint="tcp://127.0.0.1:2375") == ""
            assert _run_ddtest_with_stub_docker(tmp_dir, ctx="colima", endpoint=None) == ""

            # When the context's custom socket does not exist, do not hijack with stale ~/.colima socket.
            custom_sock.close()
            custom_sock_path.unlink()
            assert _run_ddtest_with_stub_docker(tmp_dir, ctx="colima", endpoint=f"unix://{custom_sock_path}") == ""
        finally:
            stale_sock.close()
            custom_sock.close()


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX") or os.geteuid() == 0, reason="requires non-root POSIX AF_UNIX")
def test_ddtest_scans_custom_colima_home_when_default_context_inactive():
    with _short_socket_tempdir() as raw_tmp:
        tmp_dir = pathlib.Path(raw_tmp)
        custom_home = tmp_dir / "colima"
        custom_sock_path = custom_home / "default" / "docker.sock"
        custom_sock_path.parent.mkdir(parents=True)

        custom_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            custom_sock.bind(str(custom_sock_path))
            assert (
                _run_ddtest_with_stub_docker(
                    tmp_dir,
                    ctx="default",
                    endpoint="unix:///var/run/docker.sock",
                    extra_env={"COLIMA_HOME": f"{custom_home}/"},
                )
                == f"unix://{custom_sock_path}"
            )
        finally:
            custom_sock.close()


def test_resolve_docker_host_does_not_hijack_non_colima_context(run_tests_mod, monkeypatch, tmp_path):
    default_sock = tmp_path / ".colima" / "default" / "docker.sock"
    default_sock.parent.mkdir(parents=True)

    monkeypatch.setattr(run_tests_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(run_tests_mod.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(run_tests_mod, "_socket_connectable", lambda path: path == default_sock)

    monkeypatch.setattr(run_tests_mod, "_docker_context_name", lambda env: "rancher-desktop")
    assert run_tests_mod._resolve_docker_host({}) is None

    monkeypatch.setattr(run_tests_mod, "_docker_context_name", lambda env: "default")
    assert run_tests_mod._resolve_docker_host({"DOCKER_CONTEXT": "remote-ssh"}) is None


def test_resolve_docker_host_rejects_regular_file_and_falls_back_to_stale_socket(run_tests_mod, monkeypatch, tmp_path):
    colima_sock = tmp_path / ".colima" / "default" / "docker.sock"
    colima_sock.parent.mkdir(parents=True)
    colima_sock.touch()

    monkeypatch.setattr(run_tests_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(run_tests_mod.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(run_tests_mod, "_docker_context_name", lambda env: "default")
    monkeypatch.setattr(run_tests_mod, "_socket_connectable", lambda path: False)

    assert run_tests_mod._resolve_docker_host({}) is None

    monkeypatch.setattr(run_tests_mod, "_is_socket", lambda path: path == colima_sock)
    assert run_tests_mod._resolve_docker_host({}) == f"unix://{colima_sock}"


def test_subprocess_env_injects_resolved_docker_host_once(run_tests_mod, monkeypatch):
    monkeypatch.setattr(run_tests_mod.os, "environ", {})
    calls = []

    def fake_resolve(env):
        calls.append(dict(env))
        return "unix:///Users/dev/.colima/default/docker.sock"

    monkeypatch.setattr(run_tests_mod, "_resolve_docker_host", fake_resolve)
    instance = run_tests_mod.TestRunner()

    first = instance._subprocess_env()
    second = instance._subprocess_env()

    assert first["DOCKER_HOST"] == "unix:///Users/dev/.colima/default/docker.sock"
    assert second["DOCKER_HOST"] == "unix:///Users/dev/.colima/default/docker.sock"
    assert len(calls) == 1


@pytest.mark.parametrize(
    "env_vars",
    [
        {"GITLAB_CI": "true"},
        {"DD_TEST_PODMAN_COMPAT": "1"},
        {"DOCKER_HOST": "unix:///preset/docker.sock"},
    ],
)
def test_subprocess_env_skips_resolution_in_ci_podman_or_preset_host(run_tests_mod, monkeypatch, env_vars):
    monkeypatch.setattr(run_tests_mod.os, "environ", dict(env_vars))
    resolve_mock = mock.Mock(return_value="unix:///should/not/be/used.sock")
    monkeypatch.setattr(run_tests_mod, "_resolve_docker_host", resolve_mock)

    instance = run_tests_mod.TestRunner()
    result = instance._subprocess_env()

    resolve_mock.assert_not_called()
    assert result == env_vars


class TestConfigureCIITREnvironment:
    def test_feature_branch_job_opt_in_allows_test_skipping(self, run_tests_mod):
        env = {"DD_TRACE_PY_ENABLE_ITR_TEST_SKIPPING_FOR_JOB": "true"}
        with mock.patch.dict(run_tests_mod.os.environ, {"CI_COMMIT_BRANCH": "feature/x"}):
            run_tests_mod._configure_ci_itr_environment(env, "3.12", "hash")

        assert env["DD_CIVISIBILITY_ITR_ENABLED"] == "true"
        assert env["_DD_CIVISIBILITY_ITR_PREVENT_TEST_SKIPPING"] == "0"

    def test_feature_branch_without_job_opt_in_prevents_test_skipping(self, run_tests_mod):
        env = {}
        with mock.patch.dict(run_tests_mod.os.environ, {"CI_COMMIT_BRANCH": "feature/x"}):
            run_tests_mod._configure_ci_itr_environment(env, "3.12", "hash")

        assert env["DD_CIVISIBILITY_ITR_ENABLED"] == "true"
        assert env["_DD_CIVISIBILITY_ITR_PREVENT_TEST_SKIPPING"] == "1"

    @pytest.mark.parametrize("branch", ["main", "mq-working-branch-1234", "gh-readonly-queue/main/0123456789abcdef"])
    def test_protected_branch_forces_full_suite_despite_job_opt_in(self, run_tests_mod, branch):
        # main and the merge queue always run the full test suite: the per-job
        # opt-in must not defeat the protected-branch guard.
        env = {"DD_TRACE_PY_ENABLE_ITR_TEST_SKIPPING_FOR_JOB": "true"}
        with mock.patch.dict(run_tests_mod.os.environ, {"CI_COMMIT_BRANCH": branch}):
            run_tests_mod._configure_ci_itr_environment(env, "3.12", "hash")

        assert env["DD_CIVISIBILITY_ITR_ENABLED"] == "true"
        assert env["_DD_CIVISIBILITY_ITR_PREVENT_TEST_SKIPPING"] == "1"
        assert env["_DD_CIVISIBILITY_ITR_FORCE_ENABLE_COVERAGE"] == "true"

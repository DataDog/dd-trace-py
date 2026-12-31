"""Tests for the multi-environment loop in scripts/run-tests."""

from importlib.machinery import SourceFileLoader
import importlib.util
import io
import os
import pathlib
import subprocess
import sys
import types
from unittest import mock

import pytest


_SCRIPT_PATH = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "run-tests"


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


@pytest.mark.parametrize("in_ci", [False, True])
def test_tracer_under_test_owns_split_runtime_versions(run_tests_mod, tmp_path, monkeypatch, in_ci):
    monkeypatch.setattr(run_tests_mod, "ROOT", tmp_path)
    instance = run_tests_mod.TestRunner()
    instance.in_ci = in_ci
    lockfile = tmp_path / "locked.txt"
    lockfile.write_text(
        "datadog-lambda==8.128.0\nddtrace==4.15.2\nddtrace-internal==0.6.0\nddtrace_native==0.4.0\nrequests==2.32.5\n"
    )
    environment = types.SimpleNamespace(hash="lambda", python="3.12", lockfile=lockfile)
    if in_ci:
        wheels = tmp_path / run_tests_mod.DDTRACE_TEST_WHEEL_ROOT / "3.12"
        wheels.mkdir(parents=True)
        wheel = wheels / "ddtrace-4.19.0rc1-cp312-cp312-manylinux2014_x86_64.whl"
        wheel.write_bytes(b"tracer wheel")
        project = str(wheel)
    else:
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "ddtrace"\nversion = "4.19.0rc1"\n')
        project = "-e ."

    prepared = instance._prepare_environment(environment)

    assert prepared.requirements_contents == f"datadog-lambda==8.128.0\nrequests==2.32.5\n{project}\n"

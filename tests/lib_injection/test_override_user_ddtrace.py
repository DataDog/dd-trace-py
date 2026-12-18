import json
import os
import subprocess

import pytest


# A marker baked into the stub "user-installed" ddtrace so we can tell which package
# actually got imported by the application.
USER_STUB_VERSION = "0.0.0-user-stub"


def _make_user_ddtrace_stub(stub_root):
    """Create a minimal stub ``ddtrace`` package to simulate a user-installed copy.

    The stub lives in its own directory tree so it can be placed on ``PYTHONPATH``
    independently of the injected (bundled) ddtrace site-packages. It carries a
    distinctive ``__version__`` so tests can assert which package was imported.

    Returns the directory that should be added to ``PYTHONPATH``.
    """
    stub_pkg_dir = os.path.join(stub_root, "ddtrace")
    os.makedirs(stub_pkg_dir, exist_ok=True)
    with open(os.path.join(stub_pkg_dir, "__init__.py"), "w") as f:
        f.write("__version__ = %r\n" % USER_STUB_VERSION)
    return stub_root


# Script that reports which ddtrace package the application ended up importing.
REPORT_DDTRACE_SCRIPT = """
import ddtrace

print("LOADED_DDTRACE_FILE=" + str(getattr(ddtrace, "__file__", "unknown")))
print("LOADED_DDTRACE_VERSION=" + str(getattr(ddtrace, "__version__", "unknown")))
"""


# Script that imports ddtrace (triggering the injected sitecustomize to rewrite PYTHONPATH for
# children), then spawns a child interpreter inheriting that environment and reports which
# ddtrace package the *child* resolves. This exercises the subprocess code path that rewrites
# os.environ["PYTHONPATH"].
SPAWN_CHILD_SCRIPT = """
import os
import subprocess
import sys

import ddtrace

child = subprocess.run(
    [
        sys.executable,
        "-c",
        "import ddtrace; print('CHILD_DDTRACE_FILE=' + str(getattr(ddtrace, '__file__', 'unknown')))",
    ],
    capture_output=True,
    text=True,
    env=os.environ.copy(),
    timeout=120,
)
print("PARENT_DDTRACE_FILE=" + str(getattr(ddtrace, "__file__", "unknown")))
sys.stdout.write(child.stdout)
sys.stderr.write(child.stderr)
"""


def _run_app(python_executable, env, venv_dir):
    return subprocess.run(
        [python_executable, "-c", REPORT_DDTRACE_SCRIPT],
        capture_output=True,
        text=True,
        env=env,
        cwd=venv_dir,
        check=True,
        timeout=180,
    )


def test_override_user_ddtrace_prefers_injected(test_venv, mock_telemetry_forwarder, tmp_path):
    """When DD_INJECT_EXPERIMENTAL_OVERRIDE_USER_DDTRACE is set, the injected (bundled) ddtrace
    takes precedence even though a user-installed ddtrace is present on the path.
    """
    python_executable, sitecustomize_dir, base_env, venv_dir = test_venv({})

    user_site = _make_user_ddtrace_stub(str(tmp_path / "user_site"))

    env = base_env.copy()
    venv_pythonpath = base_env.get("PYTHONPATH", "")
    # Order: sitecustomize first, then the user stub, then the venv's own path. The stub
    # appears *before* any injection, so only the override flag should cause it to be skipped.
    env["PYTHONPATH"] = os.pathsep.join([sitecustomize_dir, user_site, venv_pythonpath])
    env["DD_TRACE_DEBUG"] = "true"
    env["DD_INJECTION_ENABLED"] = "true"
    env["DD_TRACE_AGENT_URL"] = "http://localhost:9126"
    env["DD_INJECT_FORCE"] = "false"
    env["DD_INJECT_EXPERIMENTAL_OVERRIDE_USER_DDTRACE"] = "true"
    telemetry_file = mock_telemetry_forwarder(env, python_executable)

    try:
        result = _run_app(python_executable, env, venv_dir)
        stderr = result.stderr
        stdout = result.stdout

        # The override path logs a distinct message instead of "user-installed ddtrace not found".
        assert "DD_INJECT_EXPERIMENTAL_OVERRIDE_USER_DDTRACE is set, preferring injection site-packages" in stderr, (
            f"override log message not found. stderr: {stderr}"
        )

        # The injected (bundled) ddtrace was imported, NOT the user stub.
        file_line = next((line for line in stdout.splitlines() if line.startswith("LOADED_DDTRACE_FILE=")), "")
        assert "ddtrace_pkgs" in file_line, f"expected injected ddtrace to be loaded, got: {file_line!r}"
        assert "user_site" not in file_line, f"user-installed ddtrace was loaded instead of injected: {file_line!r}"
        assert ("LOADED_DDTRACE_VERSION=" + USER_STUB_VERSION) not in stdout, (
            f"user stub ddtrace was loaded, stdout: {stdout}"
        )

        # Telemetry reflects a successful injection, not an abort.
        assert telemetry_file.is_file()
        telemetry_data = json.loads(telemetry_file.read_text())
        assert telemetry_data["metadata"]["result"] == "success"
        assert telemetry_data["metadata"]["result_class"] == "success"
        points = telemetry_data["points"]
        assert len(points) == 1
        complete_metric = points[0]
        assert complete_metric["name"] == "library_entrypoint.complete"
        assert "injection_forced:false" in complete_metric["tags"]

    except subprocess.CalledProcessError as e:
        pytest.fail(f"Subprocess failed:\nExit Code: {e.returncode}\nstdout:\n{e.stdout}\nstderr:\n{e.stderr}")
    except subprocess.TimeoutExpired as e:
        pytest.fail(f"Subprocess timed out:\nstdout:\n{e.stdout}\nstderr:\n{e.stderr}")


def test_user_ddtrace_present_without_override_aborts(test_venv, mock_telemetry_forwarder, tmp_path):
    """Without the override flag, an existing user-installed ddtrace wins and injection aborts.

    This is the contrast case for ``test_override_user_ddtrace_prefers_injected`` and
    documents the default precedence behavior.
    """
    python_executable, sitecustomize_dir, base_env, venv_dir = test_venv({})

    user_site = _make_user_ddtrace_stub(str(tmp_path / "user_site"))

    env = base_env.copy()
    venv_pythonpath = base_env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join([sitecustomize_dir, user_site, venv_pythonpath])
    env["DD_TRACE_DEBUG"] = "true"
    env["DD_INJECTION_ENABLED"] = "true"
    env["DD_TRACE_AGENT_URL"] = "http://localhost:9126"
    env["DD_INJECT_FORCE"] = "false"
    # DD_INJECT_EXPERIMENTAL_OVERRIDE_USER_DDTRACE deliberately unset.
    telemetry_file = mock_telemetry_forwarder(env, python_executable)

    try:
        result = _run_app(python_executable, env, venv_dir)
        stderr = result.stderr
        stdout = result.stdout

        # Injection detects the user-installed ddtrace and aborts.
        assert "user-installed ddtrace found" in stderr, f"expected abort log, stderr: {stderr}"
        assert "DD_INJECT_EXPERIMENTAL_OVERRIDE_USER_DDTRACE is set" not in stderr

        # The user stub is what the application imported.
        file_line = next((line for line in stdout.splitlines() if line.startswith("LOADED_DDTRACE_FILE=")), "")
        assert "user_site" in file_line, f"expected user-installed ddtrace to be loaded, got: {file_line!r}"
        assert ("LOADED_DDTRACE_VERSION=" + USER_STUB_VERSION) in stdout, (
            f"expected user stub ddtrace to be loaded, stdout: {stdout}"
        )

        # Telemetry reports the abort with the already-instrumented classification.
        assert telemetry_file.is_file()
        telemetry_data = json.loads(telemetry_file.read_text())
        assert telemetry_data["metadata"]["result"] == "abort"
        assert telemetry_data["metadata"]["result_class"] == "already_instrumented"
        points = telemetry_data["points"]
        assert len(points) == 1
        abort_metric = points[0]
        assert abort_metric["name"] == "library_entrypoint.abort"
        assert "reason:ddtrace_already_present" in abort_metric["tags"]

    except subprocess.CalledProcessError as e:
        pytest.fail(f"Subprocess failed:\nExit Code: {e.returncode}\nstdout:\n{e.stdout}\nstderr:\n{e.stderr}")
    except subprocess.TimeoutExpired as e:
        pytest.fail(f"Subprocess timed out:\nstdout:\n{e.stdout}\nstderr:\n{e.stderr}")


def test_override_user_ddtrace_prefers_injected_in_child_process(test_venv, mock_telemetry_forwarder, tmp_path):
    """The override precedence is propagated to spawned child processes via PYTHONPATH.

    With a user-installed ddtrace reachable through PYTHONPATH, the rewritten PYTHONPATH must
    place the injected site-packages ahead of the user entry so that a child interpreter (which
    rebuilds sys.path from PYTHONPATH) also resolves ``import ddtrace`` to the injected package.
    """
    python_executable, sitecustomize_dir, base_env, venv_dir = test_venv({})

    user_site = _make_user_ddtrace_stub(str(tmp_path / "user_site"))

    env = base_env.copy()
    venv_pythonpath = base_env.get("PYTHONPATH", "")
    # The user stub is reachable via PYTHONPATH (not just site-packages); this is the configuration
    # in which a tail-appended injected path would lose to the user copy in a child interpreter.
    env["PYTHONPATH"] = os.pathsep.join([sitecustomize_dir, user_site, venv_pythonpath])
    env["DD_TRACE_DEBUG"] = "true"
    env["DD_INJECTION_ENABLED"] = "true"
    env["DD_TRACE_AGENT_URL"] = "http://localhost:9126"
    env["DD_INJECT_FORCE"] = "false"
    env["DD_INJECT_EXPERIMENTAL_OVERRIDE_USER_DDTRACE"] = "true"
    mock_telemetry_forwarder(env, python_executable)

    try:
        result = subprocess.run(
            [python_executable, "-c", SPAWN_CHILD_SCRIPT],
            capture_output=True,
            text=True,
            env=env,
            cwd=venv_dir,
            check=True,
            timeout=180,
        )
        stdout = result.stdout

        # Both the parent and the spawned child resolve the injected (bundled) ddtrace.
        parent_line = next((line for line in stdout.splitlines() if line.startswith("PARENT_DDTRACE_FILE=")), "")
        child_line = next((line for line in stdout.splitlines() if line.startswith("CHILD_DDTRACE_FILE=")), "")

        assert "ddtrace_pkgs" in parent_line, f"parent did not load injected ddtrace: {parent_line!r}"
        assert child_line, f"child did not report a ddtrace path. stdout: {stdout}"
        assert "ddtrace_pkgs" in child_line, f"child did not load injected ddtrace: {child_line!r}"
        assert "user_site" not in child_line, f"child loaded user-installed ddtrace: {child_line!r}"

    except subprocess.CalledProcessError as e:
        pytest.fail(f"Subprocess failed:\nExit Code: {e.returncode}\nstdout:\n{e.stdout}\nstderr:\n{e.stderr}")
    except subprocess.TimeoutExpired as e:
        pytest.fail(f"Subprocess timed out:\nstdout:\n{e.stdout}\nstderr:\n{e.stderr}")


def _write_dist_info(stub_root, distribution, version):
    dist_info = os.path.join(stub_root, f"{distribution.replace('-', '_')}-{version}.dist-info")
    os.makedirs(dist_info, exist_ok=True)
    with open(os.path.join(dist_info, "METADATA"), "w") as f:
        f.write(f"Metadata-Version: 2.1\nName: {distribution}\nVersion: {version}\n")


def _make_user_native_stub(stub_root, version=None):
    """Create a minimal stub ``_ddtrace_native`` package, the import name of ``ddtrace-native``.

    Returns the directory that should be added to ``PYTHONPATH``.
    """
    stub_pkg_dir = os.path.join(stub_root, "_ddtrace_native")
    os.makedirs(stub_pkg_dir, exist_ok=True)
    with open(os.path.join(stub_pkg_dir, "__init__.py"), "w") as f:
        f.write("")
    if version is not None:
        _write_dist_info(stub_root, "ddtrace-native", version)
    return stub_root


# Script that reports where ddtrace and the native extension were loaded from, if anywhere.
REPORT_NATIVE_SCRIPT = """
import importlib.util

spec = importlib.util.find_spec("ddtrace")
print("DDTRACE_ORIGIN=" + str(spec.origin if spec else None))
if spec is not None:
    import _ddtrace_native._native

    print("NATIVE_EXTENSION_FILE=" + str(_ddtrace_native._native.__file__))
"""


def _native_env(base_env, sitecustomize_dir, extra_paths, override):
    env = base_env.copy()
    env["PYTHONPATH"] = os.pathsep.join([sitecustomize_dir, *extra_paths, base_env.get("PYTHONPATH", "")])
    env["DD_TRACE_DEBUG"] = "true"
    env["DD_INJECTION_ENABLED"] = "true"
    env["DD_TRACE_AGENT_URL"] = "http://localhost:9126"
    env["DD_INJECT_FORCE"] = "false"
    if override:
        env["DD_INJECT_EXPERIMENTAL_OVERRIDE_USER_DDTRACE"] = "true"
    return env


def _run_native_report(python_executable, env, venv_dir):
    try:
        return subprocess.run(
            [python_executable, "-c", REPORT_NATIVE_SCRIPT],
            capture_output=True,
            text=True,
            env=env,
            cwd=venv_dir,
            check=True,
            timeout=180,
        )
    except subprocess.CalledProcessError as e:
        pytest.fail(f"Subprocess failed:\nExit Code: {e.returncode}\nstdout:\n{e.stdout}\nstderr:\n{e.stderr}")
    except subprocess.TimeoutExpired as e:
        pytest.fail(f"Subprocess timed out:\nstdout:\n{e.stdout}\nstderr:\n{e.stderr}")


def _report_value(stdout, key):
    return next((line[len(key) + 1 :] for line in stdout.splitlines() if line.startswith(key + "=")), None)


def test_user_ddtrace_native_present_without_override_aborts(test_venv, mock_telemetry_forwarder, tmp_path):
    """ddtrace-native is only installed alongside ddtrace, so a copy on its own aborts injection
    like a user-installed ddtrace does.
    """
    python_executable, sitecustomize_dir, base_env, venv_dir = test_venv({})
    user_site = _make_user_native_stub(str(tmp_path / "user_site"))
    env = _native_env(base_env, sitecustomize_dir, [user_site], override=False)
    telemetry_file = mock_telemetry_forwarder(env, python_executable)

    result = _run_native_report(python_executable, env, venv_dir)

    assert "user-installed ddtrace-native found" in result.stderr, f"expected abort log, stderr: {result.stderr}"
    # The bundle was not added to the path, so ddtrace is not importable.
    assert _report_value(result.stdout, "DDTRACE_ORIGIN") == "None", result.stdout

    telemetry_data = json.loads(telemetry_file.read_text())
    assert telemetry_data["metadata"]["result"] == "abort"
    assert telemetry_data["metadata"]["result_class"] == "already_instrumented"
    (abort_metric,) = telemetry_data["points"]
    assert abort_metric["name"] == "library_entrypoint.abort"
    assert "reason:ddtrace_native_already_present" in abort_metric["tags"]


@pytest.mark.parametrize("installed_version", [None, "0.0.1"])
def test_override_user_ddtrace_native_prefers_injected(
    test_venv, mock_telemetry_forwarder, tmp_path, installed_version
):
    """With override, the bundled native extension wins even with conflicting user metadata."""
    python_executable, sitecustomize_dir, base_env, venv_dir = test_venv({})
    user_site = _make_user_native_stub(str(tmp_path / "user_site"), version=installed_version)
    env = _native_env(base_env, sitecustomize_dir, [user_site], override=True)
    telemetry_file = mock_telemetry_forwarder(env, python_executable)

    result = _run_native_report(python_executable, env, venv_dir)

    assert "ddtrace_pkgs" in (_report_value(result.stdout, "DDTRACE_ORIGIN") or ""), result.stdout
    native_file = _report_value(result.stdout, "NATIVE_EXTENSION_FILE") or ""
    assert "ddtrace_pkgs" in native_file and "user_site" not in native_file, result.stdout

    telemetry_data = json.loads(telemetry_file.read_text())
    assert telemetry_data["metadata"]["result"] == "success"


def test_override_still_rejects_unrelated_incompatible_dependency(test_venv, mock_telemetry_forwarder, tmp_path):
    python_executable, sitecustomize_dir, base_env, venv_dir = test_venv({"opentelemetry-api": "0.17b0"})
    user_site = _make_user_native_stub(str(tmp_path / "user_site"), version="0.0.1")
    env = _native_env(base_env, sitecustomize_dir, [user_site], override=True)
    telemetry_file = mock_telemetry_forwarder(env, python_executable)

    result = _run_native_report(python_executable, env, venv_dir)

    assert _report_value(result.stdout, "DDTRACE_ORIGIN") == "None"
    telemetry = json.loads(telemetry_file.read_text())
    assert telemetry["metadata"]["result"] == "abort"
    tags = [tag for point in telemetry["points"] for tag in point["tags"]]
    assert "dependency:opentelemetry-api" in tags
    assert "dependency:ddtrace-native" not in tags


def test_override_does_not_replace_already_loaded_native_package(test_venv, mock_telemetry_forwarder, tmp_path):
    python_executable, sitecustomize_dir, base_env, venv_dir = test_venv({})
    user_site = _make_user_native_stub(str(tmp_path / "user_site"), version="0.0.1")
    env = _native_env(base_env, sitecustomize_dir, [user_site], override=True)
    telemetry_file = mock_telemetry_forwarder(env, python_executable)
    code = """
import site
import sys

import _ddtrace_native

site.main()
assert sys.modules['_ddtrace_native'] is _ddtrace_native
assert 'ddtrace' not in sys.modules
"""
    subprocess.run([python_executable, "-S", "-c", code], env=env, cwd=venv_dir, check=True, timeout=30)

    telemetry = json.loads(telemetry_file.read_text())
    assert telemetry["metadata"]["result"] == "abort"
    assert any("dependency:ddtrace-native" in point["tags"] for point in telemetry["points"])


def test_injection_loads_bundled_native_extension(test_venv, mock_telemetry_forwarder):
    """Without a user copy, injection loads the native extension from the bundle."""
    python_executable, sitecustomize_dir, base_env, venv_dir = test_venv({})
    env = _native_env(base_env, sitecustomize_dir, [], override=False)
    telemetry_file = mock_telemetry_forwarder(env, python_executable)

    result = _run_native_report(python_executable, env, venv_dir)

    assert "ddtrace_pkgs" in (_report_value(result.stdout, "DDTRACE_ORIGIN") or ""), result.stdout
    assert "ddtrace_pkgs" in (_report_value(result.stdout, "NATIVE_EXTENSION_FILE") or ""), result.stdout

    telemetry_data = json.loads(telemetry_file.read_text())
    assert telemetry_data["metadata"]["result"] == "success"

import subprocess


def test_child_loads_application_sitecustomize_when_native_import_fails(test_venv, mock_telemetry_forwarder, tmp_path):
    python_executable, sitecustomize_dir, env, venv_dir = test_venv({})
    env.update(
        PYTHONPATH=sitecustomize_dir,
        DD_INJECTION_ENABLED="true",
        DD_INJECT_FORCE="false",
        DD_INJECT_EXPERIMENTAL_OVERRIDE_USER_DDTRACE="false",
    )
    mock_telemetry_forwarder(env, python_executable)

    app_path = tmp_path / "child_app"
    native = app_path / "_ddtrace_native"
    native.mkdir(parents=True)
    (native / "__init__.py").write_text("")
    (app_path / "sitecustomize.py").write_text("print('application sitecustomize')\n")

    code = """
import os
import subprocess
import sys

assert os.environ.get('_DD_PY_SSI_INJECT') == '1', 'parent was not instrumented'
child_env = os.environ.copy()
bootstrap, *paths = child_env['PYTHONPATH'].split(os.pathsep)
child_env['PYTHONPATH'] = os.pathsep.join([bootstrap, sys.argv[1], *paths])
subprocess.run(
    [sys.executable, '-c', 'import sys; assert "ddtrace" not in sys.modules; print("child entry point")'],
    env=child_env,
    check=True,
    timeout=30,
)
"""
    result = subprocess.run(
        [python_executable, "-c", code, str(app_path)],
        env=env,
        cwd=venv_dir,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    assert result.stdout.splitlines() == ["application sitecustomize", "child entry point"], result.stderr

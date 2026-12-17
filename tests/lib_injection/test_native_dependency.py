from importlib.machinery import EXTENSION_SUFFIXES
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import wrapt


REPORT_NATIVE = """
import json
import os
import sys

print(json.dumps({
    "ddtrace": getattr(sys.modules.get("ddtrace"), "__file__", None),
    "native": getattr(sys.modules.get("_ddtrace_native"), "__file__", None),
    "native_extension": getattr(sys.modules.get("_ddtrace_native._native"), "__file__", None),
    "wrapt": getattr(sys.modules.get("wrapt"), "__file__", None),
    "native_finder_installed": any(type(finder).__module__ == '_ddtrace_injection_native' for finder in sys.meta_path),
    "sys_path": sys.path,
    "python_path": os.environ["PYTHONPATH"],
    "injected": os.environ["_DD_PY_SSI_INJECT"],
    "safe_instrumentation": os.environ["DD_TRACE_SAFE_INSTRUMENTATION_ENABLED"],
    "continuation": os.environ.get("_DD_PY_SSI_CONTINUATION"),
    "app_sitecustomize": os.environ.get("APP_SITECUSTOMIZE"),
}), flush=True)
"""


def _make_app_native_package(app_dir):
    package = app_dir / "_ddtrace_native"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("__version__ = '0.0.1'\n")
    metadata = app_dir / "ddtrace_native-0.0.1.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Name: ddtrace-native\nVersion: 0.0.1\n")
    return package / "__init__.py"


def _run_app(python, env, cwd, *, child_setup=None, child_python=None, run_grandchild=False):
    script = REPORT_NATIVE
    if child_setup is not None:
        child_python = child_python or python
        child_script = REPORT_NATIVE
        if run_grandchild:
            child_script += f"""
import subprocess
subprocess.run([{child_python!r}, '-c', {REPORT_NATIVE!r}], check=True, timeout=60)
"""
        script += f"""
import subprocess
{child_setup}
subprocess.run([{child_python!r}, '-c', {child_script!r}], check=True, timeout=60)
"""
    result = subprocess.run([python, "-c", script], capture_output=True, text=True, env=env, cwd=cwd, timeout=90)
    assert result.returncode == 0, result.stderr
    return [json.loads(line) for line in result.stdout.splitlines()]


def _injection_env(env, artifact, *, override, force):
    return {
        **env,
        "DD_INJECTION_ENABLED": "true",
        "DD_INJECT_EXPERIMENTAL_OVERRIDE_USER_DDTRACE": str(override).lower(),
        "DD_INJECT_FORCE": str(force).lower(),
        "DD_TRACE_AGENT_URL": "http://localhost:9126",
        "DD_TRACE_SAFE_INSTRUMENTATION_ENABLED": "false",
        "PYTHONPATH": str(artifact),
        "_DD_PY_SSI_INJECT": "0",
    }


@pytest.mark.parametrize("override", [False, True], ids=["normal", "override"])
def test_inject_bundled_native(test_venv, mock_telemetry_forwarder, tmp_path, override):
    python, artifact, env, venv_dir = test_venv()
    bundled_site_packages = next((Path(artifact) / "ddtrace_pkgs").iterdir())
    env = _injection_env(env, artifact, override=override, force=False)
    if override:
        app_dir = tmp_path / "app"
        _make_app_native_package(app_dir)
        env["PYTHONPATH"] += os.pathsep + str(app_dir)
    telemetry_file = mock_telemetry_forwarder(env, python)

    parent, child = _run_app(python, env, venv_dir, child_setup="")
    for state in (parent, child):
        assert state["injected"] == "1"
        assert Path(state["ddtrace"]).parent == bundled_site_packages / "ddtrace"
        assert Path(state["native"]) == bundled_site_packages / "_ddtrace_native" / "__init__.py"
        assert Path(state["native_extension"]).parent == bundled_site_packages / "_ddtrace_native"
        assert not state["native_finder_installed"]
    telemetry = json.loads(telemetry_file.read_text())
    assert telemetry["metadata"]["result"] == "success"
    assert telemetry["points"] == [{"name": "library_entrypoint.complete", "tags": ["injection_forced:false"]}]


@pytest.mark.parametrize("override", [False, True], ids=["normal", "override"])
def test_child_keeps_bundled_wrapt_ahead_of_target_venv(test_venv, tmp_path, override):
    python, artifact, env, venv_dir = test_venv()
    child_python, _, child_env, _ = test_venv()
    child_site = Path(
        subprocess.check_output(
            [child_python, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            env=child_env,
            text=True,
            timeout=60,
        ).strip()
    )
    # A conflicting distribution exists only in the target interpreter. The stub
    # cannot satisfy ddtrace's wrapt imports if it is accidentally preferred.
    (child_site / "wrapt" / "__init__.py").write_text("__version__ = '0.0.1'\n")
    metadata = next(child_site.glob("wrapt-*.dist-info/METADATA"))
    metadata.write_text("Name: wrapt\nVersion: 0.0.1\n")

    artifact = shutil.copytree(artifact, tmp_path / "with_wrapt")
    bundle = next((artifact / "ddtrace_pkgs").iterdir())
    shutil.copytree(Path(wrapt.__file__).parent, bundle / "wrapt")
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    env = _injection_env(env, artifact, override=override, force=False)
    env["PYTHONPATH"] += os.pathsep + str(app_dir)

    parent, child = _run_app(python, env, venv_dir, child_setup="", child_python=child_python)
    assert parent["injected"] == child["injected"] == "1"
    assert child["wrapt"] == str(bundle / "wrapt" / "__init__.py")
    if override:
        assert parent["wrapt"] == child["wrapt"]
    else:
        assert Path(venv_dir) in Path(parent["wrapt"]).parents
    search_path = child["sys_path"]
    if override:
        assert search_path.index(str(bundle)) < search_path.index(str(app_dir))
    else:
        assert search_path.index(str(app_dir)) < search_path.index(str(bundle))
    assert search_path.index(str(bundle)) < search_path.index(str(child_site))


def _bundled_extension(native_package):
    return next(path for suffix in EXTENSION_SUFFIXES if (path := native_package / ("_native" + suffix)).is_file())


def _deduplicate_file(source, target_dir):
    target = target_dir / source.name
    shutil.copy2(source, target)
    source.unlink()
    source.symlink_to(os.path.relpath(target, source.parent))


def test_inject_cross_tree_oci_native_links(test_venv, mock_telemetry_forwarder, tmp_path):
    python, artifact, env, venv_dir = test_venv()
    artifact = shutil.copytree(artifact, tmp_path / "deduplicated")
    pkgs_dir = artifact / "ddtrace_pkgs"
    package = next(pkgs_dir.iterdir()) / "_ddtrace_native"
    sibling = pkgs_dir / "site-packages-ddtrace-py3.12-musllinux_1_2-aarch64" / "_ddtrace_native"
    sibling.mkdir(parents=True)
    initializer = package / "__init__.py"
    extension = _bundled_extension(package)
    for path in (initializer, extension):
        _deduplicate_file(path, sibling)

    env = _injection_env(env, artifact, override=False, force=False)
    telemetry_file = mock_telemetry_forwarder(env, python)
    (state,) = _run_app(python, env, venv_dir)
    assert state["injected"] == "1"
    assert state["native"] == str(initializer)
    assert state["native_extension"] == str(extension)
    assert json.loads(telemetry_file.read_text())["metadata"]["result"] == "success"


@pytest.mark.parametrize(
    "override,scenario,expected_injected",
    [
        pytest.param(False, "shadowed", False, id="normal-child-shadowed"),
        pytest.param(True, "shadowed", True, id="override-child-shadowed"),
        pytest.param(True, "preloaded", False, id="override-child-preloaded"),
        pytest.param(True, "replacement-loader", False, id="override-child-replacement-loader"),
        pytest.param(False, "conditional-loader", True, id="normal-child-conditional-loader"),
        pytest.param(False, "user-ddtrace", False, id="normal-child-user-ddtrace"),
    ],
)
def test_child_rechecks_native_before_bootstrap(
    test_venv, mock_telemetry_forwarder, tmp_path, override, scenario, expected_injected
):
    python, artifact, env, venv_dir = test_venv()
    bundled_site_packages = next((Path(artifact) / "ddtrace_pkgs").iterdir())
    env = _injection_env(env, artifact, override=override, force=True)
    telemetry_file = mock_telemetry_forwarder(env, python)
    app_dir = tmp_path / "child_app"
    app_dir.mkdir()
    app_native = _make_app_native_package(app_dir) if scenario in ("shadowed", "preloaded") else None
    app_sitecustomize = ""
    if scenario == "conditional-loader":
        app_sitecustomize = (
            "from replace_native_loader import finder\n"
            "assert finder.find_spec('_ddtrace_native._native', None).loader is finder\n"
        )
    (app_dir / "sitecustomize.py").write_text(
        app_sitecustomize
        + 'import os\nos.environ["APP_SITECUSTOMIZE"] = os.environ.get("APP_SITECUSTOMIZE", "") + "ran"\n'
    )
    run_grandchild = scenario == "shadowed" and not override
    app_paths = [str(app_dir)]
    if run_grandchild:
        # An application entry containing the SSI path must survive exact-match rollback.
        extra_app_dir = Path(str(artifact) + "-app")
        extra_app_dir.mkdir(exist_ok=True)
        app_paths.append(str(extra_app_dir))
    child_path = os.pathsep.join((str(artifact), *app_paths, str(bundled_site_packages)))
    child_setup = f"os.environ['PYTHONPATH'] = {child_path!r}"
    if scenario == "user-ddtrace":
        (app_dir / "ddtrace.py").write_text("raise AssertionError('SSI must not import user ddtrace')\n")
        child_setup += "\nos.environ['DD_TRACE_SAFE_INSTRUMENTATION_ENABLED'] = 'false-by-app'"
    if scenario in ("preloaded", "replacement-loader", "conditional-loader"):
        pth_import = "_ddtrace_native"
        if scenario != "preloaded":
            bundled_extension = _bundled_extension(bundled_site_packages / "_ddtrace_native")
            pth_import = "replace_native_loader"
            condition = " and '_ddtrace_native' in sys.modules" if scenario == "conditional-loader" else ""
            (app_dir / "replace_native_loader.py").write_text(
                f"""
from importlib.machinery import ModuleSpec
import sys

class ReplacementLoader:
    def find_spec(self, fullname, path, target=None):
        if fullname == '_ddtrace_native._native'{condition}:
            return ModuleSpec(fullname, self, origin={str(bundled_extension)!r})

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        module.__file__ = 'replacement extension'

finder = ReplacementLoader()
sys.meta_path.insert(0, finder)
"""
            )
        child_setup += f"""
from pathlib import Path
import sysconfig
(Path(sysconfig.get_path('purelib')) / 'native_startup.pth').write_text('import {pth_import}\\n')
"""

    parent, child, *descendants = _run_app(
        python, env, venv_dir, child_setup=child_setup, run_grandchild=run_grandchild
    )
    assert parent["injected"] == "1"
    assert parent["app_sitecustomize"] is None
    assert child["app_sitecustomize"] == "ran"
    if run_grandchild:
        (grandchild,) = descendants
        assert grandchild["app_sitecustomize"] == "ranran"
        assert grandchild["python_path"] == child["python_path"]
        assert grandchild["injected"] == child["injected"]
        assert grandchild["safe_instrumentation"] == child["safe_instrumentation"]
        assert grandchild["continuation"] is None
        assert grandchild["ddtrace"] is grandchild["native"] is grandchild["native_extension"] is None
    assert not child["native_finder_installed"]
    telemetry = json.loads(telemetry_file.read_text())
    if expected_injected:
        entries = (bundled_site_packages, app_dir) if override else (app_dir, bundled_site_packages)
        assert child["python_path"] == os.pathsep.join(map(str, (artifact, *entries)))
        assert child["injected"] == "1"
        assert child["safe_instrumentation"] == "true"
        assert Path(child["ddtrace"]).parent == bundled_site_packages / "ddtrace"
        assert Path(child["native"]).parent == bundled_site_packages / "_ddtrace_native"
        assert Path(child["native_extension"]).parent == bundled_site_packages / "_ddtrace_native"
        assert telemetry["metadata"]["result"] == "success"
    else:
        assert child["injected"] == "0"
        assert child["safe_instrumentation"] == ("false-by-app" if scenario == "user-ddtrace" else "false")
        assert child["python_path"] == os.pathsep.join(app_paths)
        assert child["continuation"] is None
        assert child["ddtrace"] is None
        assert child["native"] == (str(app_native) if scenario == "preloaded" else None)
        assert child["native_extension"] is None
        assert str(bundled_site_packages) not in child["sys_path"]
        assert telemetry["metadata"]["result"] == "abort"
        (point,) = telemetry["points"]
        assert point["name"] == "library_entrypoint.abort"
        if scenario == "user-ddtrace":
            assert telemetry["metadata"]["result_class"] == "already_instrumented"
            assert "reason:ddtrace_already_present" in point["tags"]
        else:
            assert telemetry["metadata"]["result_class"] == "incompatible_runtime"
            assert "reason:incompatible_native_dependency" in point["tags"]


@pytest.mark.parametrize("cwd_on_pythonpath", [False, True], ids=["no-app-path", "cwd-app-path"])
def test_child_rolls_back_missing_bundled_extension(test_venv, mock_telemetry_forwarder, tmp_path, cwd_on_pythonpath):
    python, artifact, env, venv_dir = test_venv()
    artifact = shutil.copytree(artifact, tmp_path / "before_child")
    bundle = next((artifact / "ddtrace_pkgs").iterdir())
    extension = _bundled_extension(bundle / "_ddtrace_native")
    env = _injection_env(env, artifact, override=False, force=True)
    telemetry_file = mock_telemetry_forwarder(env, python)

    child_setup = f"os.unlink({str(extension)!r})"
    cwd = venv_dir
    if cwd_on_pythonpath:
        cwd = tmp_path / "app"
        cwd.mkdir()
        (cwd / "sitecustomize.py").write_text(
            'import os\nos.environ["APP_SITECUSTOMIZE"] = os.environ.get("APP_SITECUSTOMIZE", "") + "ran"\n'
        )
        child_setup += "\nos.environ['PYTHONPATH'] += os.pathsep"

    parent, child, *descendants = _run_app(python, env, cwd, child_setup=child_setup, run_grandchild=cwd_on_pythonpath)
    assert parent["injected"] == "1"
    assert parent["app_sitecustomize"] is None
    if cwd_on_pythonpath:
        (grandchild,) = descendants
        assert child["app_sitecustomize"] == "ran"
        assert grandchild["app_sitecustomize"] == "ranran"
    for state in (child, *descendants):
        assert state["injected"] == "0"
        assert state["safe_instrumentation"] == "false"
        assert state["continuation"] is None
        assert state["ddtrace"] is state["native"] is state["native_extension"] is None
        assert str(artifact) not in state["sys_path"]
        assert str(bundle) not in state["sys_path"]
        assert (str(cwd) in state["sys_path"]) == cwd_on_pythonpath
        assert state["python_path"] == (os.curdir if cwd_on_pythonpath else "")
    telemetry = json.loads(telemetry_file.read_text())
    assert telemetry["metadata"]["result_class"] == "incorrect_installation"
    (point,) = telemetry["points"]
    assert "reason:missing_native_dependency" in point["tags"]


@pytest.mark.parametrize("failure", ["native-import", "bootstrap", "bootstrap-app-flags"])
def test_child_rolls_back_import_and_bootstrap_failures(test_venv, tmp_path, failure):
    python, artifact, env, venv_dir = test_venv()
    artifact = shutil.copytree(artifact, tmp_path / "failing_child")
    bundle = next((artifact / "ddtrace_pkgs").iterdir())
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "sitecustomize.py").write_text(
        'import os\nos.environ["APP_SITECUSTOMIZE"] = os.environ.get("APP_SITECUSTOMIZE", "") + "ran"\n'
    )
    env = _injection_env(env, artifact, override=False, force=True)
    if failure == "native-import":
        target = _bundled_extension(bundle / "_ddtrace_native")
        replacement = "unloadable native library"
    else:
        target = bundle / "ddtrace" / "bootstrap" / "sitecustomize.py"
        replacement = "raise RuntimeError('bootstrap failure')\n"
        if failure == "bootstrap-app-flags":
            replacement = (
                "import os\n"
                "os.environ['DD_TRACE_SAFE_INSTRUMENTATION_ENABLED'] = 'app-value'\n"
                "os.environ['_DD_PY_SSI_INJECT'] = 'app-value'\n" + replacement
            )
    child_setup = f"from pathlib import Path\nPath({str(target)!r}).write_text({replacement!r})"
    if failure == "native-import":
        child_setup = f"from pathlib import Path\nPath({str(target)!r}).unlink()\n" + child_setup
    child_path = os.pathsep.join(map(str, (artifact, app_dir, bundle)))
    child_setup += f"\nos.environ['PYTHONPATH'] = {child_path!r}"

    parent, child, grandchild = _run_app(python, env, venv_dir, child_setup=child_setup, run_grandchild=True)

    assert parent["injected"] == "1"
    assert parent["app_sitecustomize"] is None
    assert child["app_sitecustomize"] == "ran"
    assert grandchild["app_sitecustomize"] == "ranran"
    for state in (child, grandchild):
        assert state["injected"] == ("app-value" if failure == "bootstrap-app-flags" else "0")
        assert state["safe_instrumentation"] == ("app-value" if failure == "bootstrap-app-flags" else "false")
        assert state["continuation"] is None
        assert state["python_path"] == str(app_dir)
        assert str(artifact) not in state["sys_path"]
        assert str(bundle) not in state["sys_path"]
        assert str(bundle / "ddtrace" / "bootstrap") not in state["sys_path"]
        assert not state["native_finder_installed"]


@pytest.mark.parametrize(
    "scenario,override",
    [
        pytest.param("shadowed", False, id="normal-shadowed"),
        pytest.param("linked-initializer", False, id="normal-shadowed-with-linked-initializer"),
        pytest.param("preloaded", False, id="normal-preloaded"),
        pytest.param("preloaded", True, id="override-preloaded"),
        pytest.param("missing", False, id="normal-missing"),
        pytest.param("missing", True, id="override-missing"),
        pytest.param("missing-extension", True, id="override-missing-extension"),
        pytest.param("python-extension", True, id="override-python-extension"),
        pytest.param("external-initializer", True, id="override-external-initializer"),
        pytest.param("external-extension", True, id="override-external-extension"),
    ],
)
def test_reject_foreign_or_missing_native_even_when_forced(
    test_venv, mock_telemetry_forwarder, tmp_path, scenario, override
):
    python, artifact, env, venv_dir = test_venv()
    if scenario == "missing":
        artifact = shutil.copytree(artifact, tmp_path / "incomplete", ignore=shutil.ignore_patterns("_ddtrace_native"))
    elif scenario in ("missing-extension", "python-extension", "external-initializer", "external-extension"):
        artifact = shutil.copytree(artifact, tmp_path / "modified")
        package = next((artifact / "ddtrace_pkgs").iterdir()) / "_ddtrace_native"
        extension = _bundled_extension(package)
        if scenario in ("missing-extension", "python-extension"):
            extension.unlink()
            # Looking up the extension must not execute the parent initializer.
            (package / "__init__.py").write_text("import os; os.environ['APP_SITECUSTOMIZE'] = 'initializer ran'\n")
            if scenario == "python-extension":
                (package / "_native.py").write_text("raise AssertionError('must not load replacement extension')\n")
        else:
            path = package / "__init__.py" if scenario == "external-initializer" else extension
            _deduplicate_file(path, tmp_path)
    bundled_site_packages = next((Path(artifact) / "ddtrace_pkgs").iterdir())
    env = _injection_env(env, artifact, override=override, force=True)
    app_dir = tmp_path / "app"
    app_native = _make_app_native_package(app_dir)
    env["PYTHONPATH"] += os.pathsep + str(app_dir)
    if scenario == "linked-initializer":
        app_native.unlink()
        app_native.symlink_to(bundled_site_packages / "_ddtrace_native" / "__init__.py")
    if scenario == "preloaded":
        # Site processes .pth files before importing sitecustomize.
        venv_site_packages = subprocess.check_output(
            [python, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True, timeout=60
        ).strip()
        (Path(venv_site_packages) / "preload_native.pth").write_text("import _ddtrace_native\n")
    telemetry_file = mock_telemetry_forwarder(env, python)

    (state,) = _run_app(python, env, venv_dir)
    assert state["ddtrace"] is None
    assert state["app_sitecustomize"] is None
    assert state["native"] == (str(app_native) if scenario == "preloaded" else None)
    assert state["native_extension"] is None
    assert state["injected"] == "0"
    assert state["safe_instrumentation"] == "false"
    assert str(bundled_site_packages) not in state["sys_path"]
    assert str(artifact) in state["sys_path"]
    assert state["python_path"] == env["PYTHONPATH"]

    telemetry = json.loads(telemetry_file.read_text())
    (point,) = telemetry["points"]
    assert point["name"] == "library_entrypoint.abort"
    if scenario in ("missing", "missing-extension"):
        assert telemetry["metadata"]["result"] == "error"
        assert telemetry["metadata"]["result_class"] == "incorrect_installation"
        assert "reason:missing_native_dependency" in point["tags"]
    else:
        assert telemetry["metadata"]["result"] == "abort"
        assert telemetry["metadata"]["result_class"] == "incompatible_runtime"
        assert "reason:incompatible_native_dependency" in point["tags"]

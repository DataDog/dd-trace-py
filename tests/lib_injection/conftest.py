from importlib import metadata
import os
import platform
import shutil
import subprocess
import sys
import tempfile


try:
    import tomllib
except ImportError:
    import tomli as tomllib

import pytest

import ddtrace


HOST_DDTRACE_VERSION = ddtrace.__version__
LIBS_INJECTION_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../lib-injection"))
LIBS_INJECTION_SRC_DIR = os.path.join(LIBS_INJECTION_DIR, "sources")
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))


def _get_ddtrace_core_dependencies():
    """Reads core dependencies from pyproject.toml."""
    with open(os.path.join(PROJECT_ROOT, "pyproject.toml"), "rb") as f:
        pyproject = tomllib.load(f)
    return pyproject["project"]["dependencies"]


DDTRACE_CORE_DEPENDENCIES = [req for req in _get_ddtrace_core_dependencies() if not req.startswith("ddtrace-native==")]


def get_platform_details():
    """Determines platform details needed for constructing the site-packages directory name."""
    python_version = platform.python_version()
    py_major_minor = ".".join(python_version.split(".")[:2])

    # Determine architecture
    current_arch = platform.machine()
    if current_arch == "x86_64":
        current_arch = "x86_64"
    elif current_arch in ["aarch64", "arm64"]:
        current_arch = "aarch64"
    else:
        current_arch = "x86_64"  # Default fallback

    return py_major_minor, "manylinux2014", current_arch


@pytest.fixture(scope="session")
def ddtrace_injection_artifact():
    """
    Session-scoped fixture to prepare the injection artifact:
    1. Copies injection source files (sitecustomize.py, etc.) into a temporary directory.
    2. Copies the installed ddtrace and ddtrace-native packages into the expected site-packages structure.
    3. Writes the host's ddtrace version to the `version` file.
    Yields: path_to_prepared_sources_dir
    """
    session_tmpdir = tempfile.mkdtemp(prefix="dd_injection_artifact_session_")
    sources_dir_in_session_tmp = os.path.join(session_tmpdir, "sources")

    try:
        # 1. Copy source files needed by lib-injection
        shutil.copytree(
            LIBS_INJECTION_SRC_DIR, sources_dir_in_session_tmp, ignore=shutil.ignore_patterns("ddtrace_pkgs")
        )

        # 2. Create the target site-packages directory structure
        py_major_minor, platform_tag, arch = get_platform_details()
        target_site_packages_name = f"site-packages-ddtrace-py{py_major_minor}-{platform_tag}-{arch}"
        target_site_packages_path = os.path.join(sources_dir_in_session_tmp, "ddtrace_pkgs", target_site_packages_name)
        os.makedirs(target_site_packages_path, exist_ok=True)

        # 3. Copy the installed ddtrace package and metadata into our temp site-packages
        host_ddtrace_path = os.path.dirname(ddtrace.__file__)
        target_ddtrace_dir = os.path.join(target_site_packages_path, "ddtrace")
        shutil.copytree(host_ddtrace_path, target_ddtrace_dir, symlinks=True)

        distribution = metadata.distribution("ddtrace")
        metadata_file = next(
            (
                path
                for path in distribution.files or ()
                if (path.name == "METADATA" and path.parent.name.endswith(".dist-info"))
                or (path.name == "PKG-INFO" and path.parent.name.endswith(".egg-info"))
            ),
            None,
        )
        if metadata_file is None:
            pytest.fail("Could not locate the installed ddtrace distribution metadata")
        metadata_dir = distribution.locate_file(metadata_file).parent
        shutil.copytree(metadata_dir, os.path.join(target_site_packages_path, metadata_dir.name))

        native_distribution = metadata.distribution("ddtrace-native")
        # Copy the wheel's metadata and any shared libraries outside the package too.
        for path in native_distribution.files or ():
            if path.is_absolute() or ".." in path.parts or path.suffix == ".pyc":
                continue
            target = os.path.join(target_site_packages_path, path)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copy2(native_distribution.locate_file(path), target)

        # 4. Write the ddtrace version file
        version_file_path = os.path.join(sources_dir_in_session_tmp, "version")
        with open(version_file_path, "w") as f:
            f.write(HOST_DDTRACE_VERSION)

        yield sources_dir_in_session_tmp

    finally:
        shutil.rmtree(session_tmpdir, ignore_errors=True)


@pytest.fixture(scope="session")
def _base_test_venv():
    """Session-scoped template venv pre-populated with core ddtrace dependencies.

    Each test clones this directory instead of re-running python -m venv and
    re-installing DDTRACE_CORE_DEPENDENCIES over the network on every test case.
    """
    session_tmpdir = tempfile.mkdtemp(prefix="dd_base_test_venv_")
    base_venv_dir = os.path.join(session_tmpdir, "venv")
    pip_cache_dir = os.path.join(session_tmpdir, "pip-cache")

    try:
        subprocess.check_call([sys.executable, "-m", "venv", "--without-pip", base_venv_dir], timeout=60)
        base_python = os.path.join(base_venv_dir, "bin", "python")

        if DDTRACE_CORE_DEPENDENCIES:
            base_env = {
                **os.environ,
                "VIRTUAL_ENV": base_venv_dir,
                "PATH": os.path.join(base_venv_dir, "bin") + os.pathsep + os.environ.get("PATH", ""),
                "PYTHONPATH": "",
            }
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "--python",
                    base_python,
                    "install",
                    "--cache-dir",
                    pip_cache_dir,
                    *DDTRACE_CORE_DEPENDENCIES,
                ],
                timeout=300,
                check=True,
                capture_output=True,
                text=True,
                env=base_env,
            )

        yield base_venv_dir, pip_cache_dir
    finally:
        shutil.rmtree(session_tmpdir, ignore_errors=True)


@pytest.fixture(scope="function")
def test_venv(ddtrace_injection_artifact, _base_test_venv):
    """
    Function-scoped fixture factory to create a clean venv for a test case,
    cloned from the session-scoped base venv with core ddtrace dependencies
    not already supplied by the injection artifact, install any other specified
    packages, and provide access to the prepared injection artifact.
    Yields a factory function that takes `packages_to_install` dict.
    The factory function returns: (path_to_python_executable, path_to_prepared_sources_dir, base_env, venv_dir)
    """
    prepared_sources_dir = ddtrace_injection_artifact
    base_venv_dir, pip_cache_dir = _base_test_venv
    venvs_to_clean = []

    def _create_test_venv(packages_to_install=None):
        venv_dir = tempfile.mkdtemp(prefix="dd_test_venv_")
        venvs_to_clean.append(venv_dir)

        try:
            shutil.copytree(base_venv_dir, venv_dir, symlinks=True, dirs_exist_ok=True)
            bin_dir = os.path.join(venv_dir, "bin")
            python_executable = os.path.join(bin_dir, "python")

            # Construct the base environment needed to run things in this venv
            base_env = {
                **os.environ,
                "VIRTUAL_ENV": venv_dir,
                "PATH": bin_dir + os.pathsep + os.environ.get("PATH", ""),
                "PYTHONPATH": "",
            }

            # Install test-specific packages
            if packages_to_install:
                install_specs = []
                for package, version in packages_to_install.items():
                    spec = f"{package}=={version}" if version else package
                    install_specs.append(spec)

                    if package == "bottle" and sys.version_info >= (3, 13):
                        install_specs.append("legacy-cgi")

                if install_specs:
                    # Use the suite's pinned pip instead of the version bundled by the target interpreter.
                    test_install_cmd = [
                        sys.executable,
                        "-m",
                        "pip",
                        "--python",
                        python_executable,
                        "install",
                        "--cache-dir",
                        pip_cache_dir,
                        *install_specs,
                    ]
                    subprocess.run(
                        test_install_cmd,
                        timeout=300,
                        check=True,
                        capture_output=True,
                        text=True,
                        env=base_env,
                    )

            return python_executable, prepared_sources_dir, base_env, venv_dir

        except Exception as e:
            pytest.fail(f"Failed to create or setup test venv {venv_dir}: {e}")

    yield _create_test_venv

    for venv_path in venvs_to_clean:
        shutil.rmtree(venv_path, ignore_errors=True)


@pytest.fixture
def mock_telemetry_forwarder(tmp_path):
    def _setup(env, python_executable):
        telemetry_output_file = tmp_path / "telemetry.json"
        forwarder_script_file = tmp_path / "forwarder.sh"
        # Create a mock forwarder shell script. This script will be executed by sitecustomize.py
        # and will write the telemetry payload to a file that we can inspect.
        forwarder_script_file.write_text(
            f"""#!/bin/sh
cat > "{telemetry_output_file}"
"""
        )
        os.chmod(forwarder_script_file, 0o755)

        env["DD_TELEMETRY_FORWARDER_PATH"] = str(forwarder_script_file)
        return telemetry_output_file

    return _setup

"""Static and system libddwaf packaging."""

import os
from pathlib import Path
import shutil
import types

import pytest


SETUP_PY = Path(__file__).resolve().parents[2] / "setup.py"


def _library_downloader(tmp_path):
    """Exec the build_py subclass of setup.py with a stub setuptools base."""
    source = SETUP_PY.read_text()
    code = source[source.index("class LibraryDownloader(BuildPyCommand):") : source.index("class CleanLibraries(")]
    here = tmp_path / "source"
    (here / "ddtrace").mkdir(parents=True)
    libddwaf_dir = here / "ddtrace" / "appsec" / "_ddwaf" / "libddwaf"

    class StubBuildPy:
        """Copies into build_lib the way setuptools does: never removing anything."""

        editable_mode = False
        user_options = []
        boolean_options = []

        def initialize_options(self):
            pass

        def run(self):
            shutil.copytree(here / "ddtrace", Path(self.build_lib) / "ddtrace", dirs_exist_ok=True)

    namespace = {
        "os": os,
        "shutil": shutil,
        "Path": Path,
        "BuildPyCommand": StubBuildPy,
        "CURRENT_OS": "Linux",
        "CustomBuildExt": type("CustomBuildExt", (), {"INCREMENTAL": True}),
        "CleanLibraries": type("CleanLibraries", (), {"remove_artifacts": staticmethod(lambda: None)}),
        "HERE": here,
        "LIBDDWAF_DOWNLOAD_DIR": libddwaf_dir,
        "IS_EDITABLE": False,
        "_WHEEL_EXCLUDED_EXTENSIONS": frozenset([".c"]),
    }
    exec(code, namespace)  # noqa: S102
    downloader = namespace["LibraryDownloader"]()
    downloader.initialize_options()
    downloader.build_lib = str(tmp_path / "build" / "lib")
    return downloader, libddwaf_dir


def _bundled_library(libddwaf_dir, arch="aarch64"):
    lib_dir = libddwaf_dir / arch / "lib"
    lib_dir.mkdir(parents=True, exist_ok=True)
    library = lib_dir / "libddwaf.so"
    library.write_text("")
    return library


def _staged(downloader):
    staged = Path(downloader.build_lib) / "ddtrace" / "appsec" / "_ddwaf" / "libddwaf"
    return sorted(p.name for p in staged.rglob("*") if p.is_file())


@pytest.mark.parametrize("no_bundle", [False, True])
def test_build_modes_package_no_shared_library(tmp_path, no_bundle):
    downloader, libddwaf_dir = _library_downloader(tmp_path)
    _bundled_library(libddwaf_dir)
    # Also seed a stale staged copy directly in build_lib to verify _clean_staged_libddwaf().
    stale_staged = Path(downloader.build_lib) / "ddtrace" / "appsec" / "_ddwaf" / "libddwaf"
    _bundled_library(stale_staged)
    downloader.no_bundle_libddwaf = no_bundle

    downloader.run()

    assert _staged(downloader) == []


def test_the_option_is_declared_as_a_boolean_build_py_option(tmp_path):
    downloader, _ = _library_downloader(tmp_path)

    assert ("no-bundle-libddwaf", None) == type(downloader).user_options[-1][:2]
    assert "no-bundle-libddwaf" in type(downloader).boolean_options
    assert downloader.no_bundle_libddwaf == 0


def test_setup_cfg_sets_the_option_on_the_build_py_command(tmp_path, monkeypatch):
    """The documented way to pass the option: setuptools maps setup.cfg onto the command."""
    from setuptools.command.build_py import build_py
    from setuptools.dist import Distribution

    source = SETUP_PY.read_text()
    code = source[source.index("class LibraryDownloader(BuildPyCommand):") : source.index("class CleanLibraries(")]
    namespace = {"BuildPyCommand": build_py, "CURRENT_OS": "Linux"}
    exec(code, namespace)  # noqa: S102

    (tmp_path / "setup.cfg").write_text("[build_py]\nno_bundle_libddwaf = 1\n")
    monkeypatch.chdir(tmp_path)
    distribution = Distribution({"script_name": "setup.py", "cmdclass": {"build_py": namespace["LibraryDownloader"]}})
    distribution.parse_config_files()

    command = distribution.get_command_obj("build_py")

    assert isinstance(command, namespace["LibraryDownloader"])
    assert command.no_bundle_libddwaf is True
    assert command.waf_mode() == "system"


@pytest.mark.parametrize("system", ["Darwin", "Windows"])
def test_unbundled_mode_is_rejected_before_removing_artifacts(tmp_path, system):
    downloader, directory = _library_downloader(tmp_path)
    library = _bundled_library(directory)
    downloader.no_bundle_libddwaf = 1
    type(downloader).run.__globals__["CURRENT_OS"] = system
    with pytest.raises(RuntimeError, match="only supported on Linux and FreeBSD"):
        downloader.run()
    assert library.exists()


def test_configure_waf_build_sets_feature_and_offline_mode(tmp_path, monkeypatch):
    source = SETUP_PY.read_text()
    code = source[source.index("def configure_waf_build(") : source.index("class PatchedDistribution(")]
    namespace = {"os": os, "Path": Path, "CURRENT_OS": "Linux"}
    exec(code, namespace)  # noqa: S102
    configure_waf_build = namespace["configure_waf_build"]

    prefix = tmp_path / "syswaf"
    (prefix / "include").mkdir(parents=True)
    (prefix / "include" / "ddwaf.h").write_text("")
    (prefix / "lib").mkdir()
    monkeypatch.setenv("LIBDDWAF_PREFIX", str(prefix))

    ext = types.SimpleNamespace(features=["stats"], env=types.SimpleNamespace(env={}))

    def _dist(mode: str):
        build_py_cmd = types.SimpleNamespace(waf_mode=lambda: mode)
        return types.SimpleNamespace(
            get_command_obj=lambda _name: build_py_cmd,
            rust_extensions=[ext],
        )

    assert configure_waf_build(_dist("system")) == "system"
    assert "waf-system" in ext.features
    assert ext.env.env["CARGO_NET_OFFLINE"] == "true"
    assert ext.env.env["LIBDDWAF_PREFIX"] == str(prefix.resolve())

    monkeypatch.delenv("LIBDDWAF_PREFIX")
    assert configure_waf_build(_dist("static")) == "static"
    assert "waf-system" not in ext.features
    assert "CARGO_NET_OFFLINE" not in ext.env.env
    assert "LIBDDWAF_PREFIX" not in ext.env.env

from importlib import import_module
from pathlib import Path
import sys

import pytest

from ddtrace.internal.packages import filename_to_package
from ddtrace.internal.packages import is_third_party
from ddtrace.internal.packages import is_user_code


@pytest.mark.parametrize(
    "module_name",
    (
        "code",
        "context_state",
        "coverage_lines",
        "installer",
        "instrumentation",
        "instrumented_mode",
        "mode",
        "multiprocessing_coverage",
        "report",
        "threading_coverage",
        "util",
        pytest.param("instrumentation_py3_9", marks=pytest.mark.skipif(sys.version_info[:2] != (3, 9), reason="3.9")),
        pytest.param(
            "instrumentation_py3_10", marks=pytest.mark.skipif(sys.version_info[:2] != (3, 10), reason="3.10")
        ),
        pytest.param(
            "instrumentation_py3_11", marks=pytest.mark.skipif(sys.version_info[:2] != (3, 11), reason="3.11")
        ),
        pytest.param("instrumentation_py3_12", marks=pytest.mark.skipif(sys.version_info < (3, 12), reason="3.12+")),
        pytest.param(
            "import_instrumentation_py3_12", marks=pytest.mark.skipif(sys.version_info < (3, 12), reason="3.12+")
        ),
        pytest.param("instrumentation_py3_16", marks=pytest.mark.skipif(sys.version_info < (3, 16), reason="3.16+")),
    ),
)
def test_coverage_bridge_preserves_module_identity(module_name):
    legacy = import_module(f"ddtrace.internal.coverage.{module_name}")
    extracted = import_module(f"_ddtrace_coverage.{module_name}")

    assert legacy is extracted


def test_coverage_bridge_resolves_to_sdk_owned_code():
    module = import_module("ddtrace.internal.coverage.coverage_lines")

    assert module.__file__ is not None
    path = Path(module.__file__)
    distribution = filename_to_package(path)
    assert distribution is not None
    assert distribution.name == "ddtrace-coverage"
    assert not is_user_code(path)
    assert not is_user_code(str(path))
    assert not is_third_party(path)


def test_coverage_lookalike_in_application_root_is_user_code(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(tmp_path))
    app_package = tmp_path / "_ddtrace_coverage"
    app_package.mkdir()
    (app_package / "__init__.py").touch()
    path = app_package / "coverage_lines.py"
    path.touch()

    assert is_user_code(path)
    assert is_user_code(str(path))

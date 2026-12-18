from importlib import import_module
import sys

import pytest

from ddtrace.internal.telemetry.inputs import is_library_code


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
    assert is_library_code(module.__file__)

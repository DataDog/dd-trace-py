from importlib import import_module
import sys

import pytest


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

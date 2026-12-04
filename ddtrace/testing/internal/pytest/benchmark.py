"""Bridge: this module *is* ``_ddtrace_testing.internal.pytest.benchmark``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from dataclasses import dataclass as dataclass  # noqa: F401

    from _ddtrace_testing.internal.pytest.benchmark import BENCHMARK_INFO_TAG as BENCHMARK_INFO_TAG  # noqa: F401
    from _ddtrace_testing.internal.pytest.benchmark import (
        METRICS_TO_PYTEST_BENCHMARK_ATTRS as METRICS_TO_PYTEST_BENCHMARK_ATTRS,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest.benchmark import (
        TAGS_TO_PYTEST_BENCHMARK_ATTRS as TAGS_TO_PYTEST_BENCHMARK_ATTRS,
    )  # noqa: F401
    from _ddtrace_testing.internal.pytest.benchmark import BenchmarkData as BenchmarkData  # noqa: F401
    from _ddtrace_testing.internal.pytest.benchmark import (
        get_benchmark_tags_and_metrics as get_benchmark_tags_and_metrics,
    )  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.pytest.benchmark")

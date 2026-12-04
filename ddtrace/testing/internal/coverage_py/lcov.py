"""Bridge: this module *is* ``_ddtrace_testing.internal.coverage_py.lcov``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from inspect import signature as signature  # noqa: F401
    from io import StringIO as StringIO  # noqa: F401

    from _ddtrace_testing.internal.coverage_py.lcov import _LCOV_AVAILABLE as _LCOV_AVAILABLE  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.lcov import _clear_legacy_caches as _clear_legacy_caches  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.lcov import (
        _get_legacy_analysis_to_report as _get_legacy_analysis_to_report,
    )  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.lcov import (
        _StreamingLcovReporter as _StreamingLcovReporter,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.lcov import report_lcov as report_lcov  # noqa: F401
    from coverage import Coverage as Coverage  # noqa: F401
    from coverage.control import override_config as override_config  # noqa: F401
    from coverage.exceptions import NoDataError as NoDataError  # noqa: F401
    from coverage.exceptions import NotPython as NotPython  # noqa: F401
    from coverage.files import GlobMatcher as GlobMatcher  # noqa: F401
    from coverage.files import prep_patterns as prep_patterns  # noqa: F401
    from coverage.lcovreport import LcovReporter as LcovReporter  # noqa: F401
    from coverage.report_core import get_analysis_to_report as get_analysis_to_report  # noqa: F401
    from coverage.report_core import render_report as render_report  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.coverage_py.lcov")

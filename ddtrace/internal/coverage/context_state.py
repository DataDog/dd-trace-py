"""Bridge: this module *is* ``_ddtrace_coverage.context_state``, from the extracted ``ddtrace-coverage`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from collections import defaultdict as defaultdict  # noqa: F401
    from contextvars import ContextVar as ContextVar  # noqa: F401

    from _ddtrace_coverage.context_state import _PY_GE_314 as _PY_GE_314  # noqa: F401
    from _ddtrace_coverage.context_state import _CollectorLike as _CollectorLike  # noqa: F401
    from _ddtrace_coverage.context_state import _get_active_collector as _get_active_collector  # noqa: F401
    from _ddtrace_coverage.context_state import _get_ctx_collector as _get_ctx_collector  # noqa: F401
    from _ddtrace_coverage.context_state import _get_ctx_covered_files as _get_ctx_covered_files  # noqa: F401
    from _ddtrace_coverage.context_state import _get_ctx_covered_lines as _get_ctx_covered_lines  # noqa: F401
    from _ddtrace_coverage.context_state import _tls_coverage as _tls_coverage  # noqa: F401
    from _ddtrace_coverage.context_state import ctx_collectors as ctx_collectors  # noqa: F401
    from _ddtrace_coverage.context_state import ctx_coverage_enabled as ctx_coverage_enabled  # noqa: F401
    from _ddtrace_coverage.context_state import ctx_is_import_coverage as ctx_is_import_coverage  # noqa: F401
    from _ddtrace_coverage.coverage_lines import CoverageLines as CoverageLines  # noqa: F401
    from _ddtrace_internal.compat import is_at_least_py as is_at_least_py  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_coverage.context_state")

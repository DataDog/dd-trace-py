"""Bridge: this module *is* ``_ddtrace_coverage.report``, from the extracted ``ddtrace-coverage`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from pathlib import Path as Path  # noqa: F401

    from _ddtrace_coverage.report import NOCOVER_PRAGMA_RE as NOCOVER_PRAGMA_RE  # noqa: F401
    from _ddtrace_coverage.report import _get_ast_for_path as _get_ast_for_path  # noqa: F401
    from _ddtrace_coverage.report import _get_relative_path_strings as _get_relative_path_strings  # noqa: F401
    from _ddtrace_coverage.report import _nocover_command as _nocover_command  # noqa: F401
    from _ddtrace_coverage.report import ast_cache as ast_cache  # noqa: F401
    from _ddtrace_coverage.report import find_statement_for_line as find_statement_for_line  # noqa: F401
    from _ddtrace_coverage.report import gen_json_report as gen_json_report  # noqa: F401
    from _ddtrace_coverage.report import no_cover as no_cover  # noqa: F401
    from _ddtrace_coverage.report import print_coverage_report as print_coverage_report  # noqa: F401
    from _ddtrace_coverage.report import w as w  # noqa: F401
    from _ddtrace_coverage.util import collapse_ranges as collapse_ranges  # noqa: F401
    from _ddtrace_internal.utils.paths import relative_path as relative_path  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_coverage.report")

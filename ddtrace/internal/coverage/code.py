"""Bridge: this module *is* ``_ddtrace_coverage.code``, from the extracted ``ddtrace-coverage`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from collections import OrderedDict as OrderedDict  # noqa: F401
    from collections import defaultdict as defaultdict  # noqa: F401
    from copy import deepcopy as deepcopy  # noqa: F401
    from inspect import getmodule as getmodule  # noqa: F401
    from pathlib import Path as Path  # noqa: F401
    from types import CodeType as CodeType  # noqa: F401
    from types import ModuleType as ModuleType  # noqa: F401

    from _ddtrace_coverage.code import _DEFAULT_EXCLUDE_PATHS as _DEFAULT_EXCLUDE_PATHS  # noqa: F401
    from _ddtrace_coverage.code import (
        _FILE_LEVEL_COVERED_PATHS_CACHE_MAX_SIZE as _FILE_LEVEL_COVERED_PATHS_CACHE_MAX_SIZE,
    )  # noqa: F401
    from _ddtrace_coverage.code import _SITE_PACKAGES_DIRNAMES as _SITE_PACKAGES_DIRNAMES  # noqa: F401
    from _ddtrace_coverage.code import ModuleCodeCollector as ModuleCodeCollector  # noqa: F401
    from _ddtrace_coverage.code import _is_site_packages_path as _is_site_packages_path  # noqa: F401
    from _ddtrace_coverage.code import _original_exec as _original_exec  # noqa: F401
    from _ddtrace_coverage.code import log as log  # noqa: F401
    from _ddtrace_coverage.context_state import _PY_GE_314 as _PY_GE_314  # noqa: F401
    from _ddtrace_coverage.context_state import _get_active_collector as _get_active_collector  # noqa: F401
    from _ddtrace_coverage.context_state import _get_ctx_collector as _get_ctx_collector  # noqa: F401
    from _ddtrace_coverage.context_state import _get_ctx_covered_files as _get_ctx_covered_files  # noqa: F401
    from _ddtrace_coverage.context_state import _get_ctx_covered_lines as _get_ctx_covered_lines  # noqa: F401
    from _ddtrace_coverage.context_state import _tls_coverage as _tls_coverage  # noqa: F401
    from _ddtrace_coverage.context_state import ctx_collectors as ctx_collectors  # noqa: F401
    from _ddtrace_coverage.context_state import ctx_coverage_enabled as ctx_coverage_enabled  # noqa: F401
    from _ddtrace_coverage.context_state import ctx_is_import_coverage as ctx_is_import_coverage  # noqa: F401
    from _ddtrace_coverage.coverage_lines import CoverageLines as CoverageLines  # noqa: F401
    from _ddtrace_coverage.instrumented_mode import InstrumentedCoverage as InstrumentedCoverage  # noqa: F401
    from _ddtrace_coverage.mode import CollectorContract as CollectorContract  # noqa: F401
    from _ddtrace_coverage.mode import CoverageMode as CoverageMode  # noqa: F401
    from _ddtrace_coverage.report import gen_json_report as gen_json_report  # noqa: F401
    from _ddtrace_coverage.report import print_coverage_report as print_coverage_report  # noqa: F401
    from _ddtrace_coverage.util import collapse_ranges as collapse_ranges  # noqa: F401
    from _ddtrace_coverage.util import is_file_level_coverage_enabled as is_file_level_coverage_enabled  # noqa: F401
    from _ddtrace_coverage.util import resolved_path as resolved_path  # noqa: F401
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.module import ModuleWatchdog as ModuleWatchdog  # noqa: F401
    from _ddtrace_internal.utils.inspection import resolved_code_origin as resolved_code_origin  # noqa: F401
    from _ddtrace_internal.utils.paths import is_contained as is_contained  # noqa: F401
    from _ddtrace_internal.utils.paths import relative_path as relative_path  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_coverage.code")

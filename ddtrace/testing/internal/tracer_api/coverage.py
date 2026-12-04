"""Bridge: this module *is* ``_ddtrace_testing.internal.tracer_api.coverage``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from pathlib import Path as Path  # noqa: F401

    from _ddtrace_coverage.code import ModuleCodeCollector as ModuleCodeCollector  # noqa: F401
    from _ddtrace_coverage.coverage_lines import CoverageLines as CoverageLines  # noqa: F401
    from _ddtrace_coverage.util import resolved_path as resolved_path  # noqa: F401
    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.utils.paths import relative_path as relative_path  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import (
        get_coverage_percentage as _get_coverage_percentage,  # noqa: F401
    )
    from _ddtrace_testing.internal.coverage_py.patch import patch as patch_coverage  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import run_coverage_report as run_coverage_report  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.patch import unpatch as unpatch_coverage  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.utils import (
        _is_coverage_invoked_by_coverage_run as _is_coverage_invoked_by_coverage_run,
    )  # noqa: F401
    from _ddtrace_testing.internal.coverage_py.utils import _is_coverage_patched as _is_coverage_patched  # noqa: F401
    from _ddtrace_testing.internal.logging import catch_and_log_exceptions as catch_and_log_exceptions  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.coverage import _FILE_LEVEL_BITMAP as _FILE_LEVEL_BITMAP  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.coverage import CoverageData as CoverageData  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.coverage import (
        _relative_coverage_path as _relative_coverage_path,  # noqa: F401
    )
    from _ddtrace_testing.internal.tracer_api.coverage import coverage_collection as coverage_collection  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.coverage import (
        get_coverage_percentage as get_coverage_percentage,  # noqa: F401
    )
    from _ddtrace_testing.internal.tracer_api.coverage import install_coverage as install_coverage  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.coverage import (
        install_coverage_percentage as install_coverage_percentage,  # noqa: F401
    )
    from _ddtrace_testing.internal.tracer_api.coverage import log as log  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.coverage import uninstall_coverage as uninstall_coverage  # noqa: F401
    from _ddtrace_testing.internal.tracer_api.coverage import (
        uninstall_coverage_percentage as uninstall_coverage_percentage,
    )  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.tracer_api.coverage")

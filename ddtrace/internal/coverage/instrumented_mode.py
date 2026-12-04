"""Bridge: this module *is* ``_ddtrace_coverage.instrumented_mode``, from the extracted ``ddtrace-coverage`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from pathlib import Path as Path  # noqa: F401
    from types import CodeType as CodeType  # noqa: F401
    from types import ModuleType as ModuleType  # noqa: F401

    from _ddtrace_coverage.coverage_lines import CoverageLines as CoverageLines  # noqa: F401
    from _ddtrace_coverage.instrumented_mode import _EMPTY_MODULE_BYTES as _EMPTY_MODULE_BYTES  # noqa: F401
    from _ddtrace_coverage.instrumented_mode import _PY_GE_312 as _PY_GE_312  # noqa: F401
    from _ddtrace_coverage.instrumented_mode import _PY_GE_313 as _PY_GE_313  # noqa: F401
    from _ddtrace_coverage.instrumented_mode import InstrumentedCoverage as InstrumentedCoverage  # noqa: F401
    from _ddtrace_coverage.instrumented_mode import log as log  # noqa: F401
    from _ddtrace_coverage.mode import CollectorContract as CollectorContract  # noqa: F401
    from _ddtrace_coverage.mode import CoverageMode as CoverageMode  # noqa: F401
    from _ddtrace_coverage.mode import ImportName as ImportName  # noqa: F401
    from _ddtrace_coverage.util import is_import_data_enabled as is_import_data_enabled  # noqa: F401
    from _ddtrace_coverage.util import resolved_path as resolved_path  # noqa: F401
    from _ddtrace_coverage.util import warn_import_data_disabled as warn_import_data_disabled  # noqa: F401
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.utils.obfuscation import is_obfuscated_code as is_obfuscated_code  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_coverage.instrumented_mode")

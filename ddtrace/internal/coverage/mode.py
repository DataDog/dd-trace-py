"""Bridge: this module *is* ``_ddtrace_coverage.mode``, from the extracted ``ddtrace-coverage`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from collections import defaultdict as defaultdict  # noqa: F401
    from pathlib import Path as Path  # noqa: F401
    from types import CodeType as CodeType  # noqa: F401
    from types import ModuleType as ModuleType  # noqa: F401

    from _ddtrace_coverage.coverage_lines import CoverageLines as CoverageLines  # noqa: F401
    from _ddtrace_coverage.mode import CollectorContract as CollectorContract  # noqa: F401
    from _ddtrace_coverage.mode import CoverageMode as CoverageMode  # noqa: F401
    from _ddtrace_coverage.mode import ImportName as ImportName  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_coverage.mode")

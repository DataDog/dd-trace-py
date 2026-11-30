"""Bridge to the extracted ``ddtrace-coverage`` package: this module *is* ``_ddtrace_coverage.coverage_lines``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. (``import_module``, not ``import x.y as z``: a package attribute can shadow
a submodule, as ``settings.env`` does.) The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from typing import Any

    from _ddtrace_coverage.coverage_lines import CoverageLines as CoverageLines  # noqa: F401
    from _ddtrace_coverage.coverage_lines import _bit_count as _bit_count  # noqa: F401
    from _ddtrace_coverage.coverage_lines import _bit_count_compat as _bit_count_compat  # noqa: F401

    def __getattr__(name: str) -> Any: ...

else:
    sys.modules[__name__] = import_module("_ddtrace_coverage.coverage_lines")

"""Bridge: this module *is* ``_ddtrace_testing.internal.coverage_py.constants``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_testing.internal.coverage_py.constants import PCT_COVERED_KEY as PCT_COVERED_KEY  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_testing.internal.coverage_py.constants")

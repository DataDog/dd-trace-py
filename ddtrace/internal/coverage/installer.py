"""Bridge: this module *is* ``_ddtrace_coverage.installer``, from the extracted ``ddtrace-coverage`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from pathlib import Path as Path  # noqa: F401

    from _ddtrace_coverage.code import ModuleCodeCollector as ModuleCodeCollector  # noqa: F401
    from _ddtrace_coverage.installer import install as install  # noqa: F401
    from _ddtrace_coverage.multiprocessing_coverage import (
        _patch_multiprocessing as _patch_multiprocessing,  # noqa: F401
    )
    from _ddtrace_coverage.threading_coverage import _patch_threading as _patch_threading  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_coverage.installer")

"""Bridge: this module *is* ``_ddtrace_coverage.threading_coverage``,
from the extracted ``ddtrace-coverage`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from queue import Queue as Queue  # noqa: F401

    from _ddtrace_coverage.code import ModuleCodeCollector as ModuleCodeCollector  # noqa: F401
    from _ddtrace_coverage.threading_coverage import DD_PATCH_ATTR as DD_PATCH_ATTR  # noqa: F401
    from _ddtrace_coverage.threading_coverage import CoverageCollectingThread as CoverageCollectingThread  # noqa: F401
    from _ddtrace_coverage.threading_coverage import Thread as Thread  # noqa: F401
    from _ddtrace_coverage.threading_coverage import _is_patched as _is_patched  # noqa: F401
    from _ddtrace_coverage.threading_coverage import _patch_threading as _patch_threading  # noqa: F401
    from _ddtrace_coverage.threading_coverage import log as log  # noqa: F401
    from _ddtrace_coverage.threading_coverage import thread_boostrap_inner as thread_boostrap_inner  # noqa: F401
    from _ddtrace_coverage.threading_coverage import thread_init as thread_init  # noqa: F401
    from _ddtrace_coverage.threading_coverage import thread_join as thread_join  # noqa: F401
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_coverage.threading_coverage")

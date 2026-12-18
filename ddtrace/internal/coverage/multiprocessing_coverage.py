"""Bridge: this module *is* ``_ddtrace_coverage.multiprocessing_coverage``,
from the extracted ``ddtrace-coverage`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from collections import defaultdict as defaultdict  # noqa: F401
    from multiprocessing.connection import Connection as Connection  # noqa: F401
    from pathlib import Path as Path  # noqa: F401

    from _ddtrace_coverage.code import ModuleCodeCollector as ModuleCodeCollector  # noqa: F401
    from _ddtrace_coverage.context_state import _get_ctx_covered_lines as _get_ctx_covered_lines  # noqa: F401
    from _ddtrace_coverage.context_state import ctx_coverage_enabled as ctx_coverage_enabled  # noqa: F401
    from _ddtrace_coverage.coverage_lines import CoverageLines as CoverageLines  # noqa: F401
    from _ddtrace_coverage.multiprocessing_coverage import DD_PATCH_ATTR as DD_PATCH_ATTR  # noqa: F401
    from _ddtrace_coverage.multiprocessing_coverage import BaseProcess as BaseProcess  # noqa: F401
    from _ddtrace_coverage.multiprocessing_coverage import (
        CoverageCollectingMultiprocess as CoverageCollectingMultiprocess,
    )  # noqa: F401
    from _ddtrace_coverage.multiprocessing_coverage import Stowaway as Stowaway  # noqa: F401
    from _ddtrace_coverage.multiprocessing_coverage import _is_patched as _is_patched  # noqa: F401
    from _ddtrace_coverage.multiprocessing_coverage import (
        _patch_multiprocessing as _patch_multiprocessing,  # noqa: F401
    )
    from _ddtrace_coverage.multiprocessing_coverage import (
        base_process_bootstrap as base_process_bootstrap,  # noqa: F401
    )
    from _ddtrace_coverage.multiprocessing_coverage import base_process_close as base_process_close  # noqa: F401
    from _ddtrace_coverage.multiprocessing_coverage import base_process_init as base_process_init  # noqa: F401
    from _ddtrace_coverage.multiprocessing_coverage import base_process_join as base_process_join  # noqa: F401
    from _ddtrace_coverage.multiprocessing_coverage import base_process_kill as base_process_kill  # noqa: F401
    from _ddtrace_coverage.multiprocessing_coverage import (
        base_process_terminate as base_process_terminate,  # noqa: F401
    )
    from _ddtrace_coverage.multiprocessing_coverage import log as log  # noqa: F401
    from _ddtrace_coverage.threading_coverage import _patch_threading as _patch_threading  # noqa: F401
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_coverage.multiprocessing_coverage")

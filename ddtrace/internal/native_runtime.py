"""Bridge: this module *is* ``_ddtrace_internal.native_runtime``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from functools import cache as cache  # noqa: F401

    from _ddtrace_internal import atexit as atexit  # noqa: F401
    from _ddtrace_internal import forksafe as forksafe  # noqa: F401
    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.native_runtime import (
        _DEFAULT_SHUTDOWN_TIMEOUT_MS as _DEFAULT_SHUTDOWN_TIMEOUT_MS,  # noqa: F401
    )
    from _ddtrace_internal.native_runtime import NativeRuntime as NativeRuntime  # noqa: F401
    from _ddtrace_internal.native_runtime import _is_darwin as _is_darwin  # noqa: F401
    from _ddtrace_internal.native_runtime import get_native_runtime as get_native_runtime  # noqa: F401
    from _ddtrace_internal.native_runtime import log as log  # noqa: F401
    from _ddtrace_native import SharedRuntime as SharedRuntime  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.native_runtime")

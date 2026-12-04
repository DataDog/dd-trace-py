"""Bridge: this module *is* ``_ddtrace_internal.atexit``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.atexit import _atexit_wrapped as _atexit_wrapped  # noqa: F401
    from _ddtrace_internal.atexit import _make_safe_wrapper as _make_safe_wrapper  # noqa: F401
    from _ddtrace_internal.atexit import log as log  # noqa: F401
    from _ddtrace_internal.atexit import register as register  # noqa: F401
    from _ddtrace_internal.atexit import register_on_exit_signal as register_on_exit_signal  # noqa: F401
    from _ddtrace_internal.atexit import unregister as unregister  # noqa: F401
    from _ddtrace_internal.logger import logger_name as logger_name  # noqa: F401
    from _ddtrace_internal.threads import is_main_thread as is_main_thread  # noqa: F401
    from _ddtrace_internal.utils import signals as signals  # noqa: F401
    from _ddtrace_native import config as _native_config  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.atexit")

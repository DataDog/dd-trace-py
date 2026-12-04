"""Bridge: this module *is* ``_ddtrace_internal._unpatched``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal._unpatched import _gc as _gc  # noqa: F401
    from _ddtrace_internal._unpatched import _threading as _threading  # noqa: F401
    from _ddtrace_internal._unpatched import loaded_modules as loaded_modules  # noqa: F401
    from _ddtrace_internal._unpatched import previous_loaded_modules as previous_loaded_modules  # noqa: F401
    from _ddtrace_internal._unpatched import threading_Event as threading_Event  # noqa: F401
    from _ddtrace_internal._unpatched import threading_Lock as threading_Lock  # noqa: F401
    from _ddtrace_internal._unpatched import threading_RLock as threading_RLock  # noqa: F401
    from _ddtrace_internal._unpatched import unpatched_close as unpatched_close  # noqa: F401
    from _ddtrace_internal._unpatched import unpatched_json_loads as unpatched_json_loads  # noqa: F401
    from _ddtrace_internal._unpatched import unpatched_open as unpatched_open  # noqa: F401
    from _ddtrace_internal._unpatched import unpatched_Popen as unpatched_Popen  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal._unpatched")

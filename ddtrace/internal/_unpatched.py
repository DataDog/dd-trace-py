"""Keep the legacy import path for :mod:`_ddtrace_internal._unpatched`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from builtins import open as unpatched_open  # noqa: F401
    import gc as _gc  # noqa: F401
    from json import loads as unpatched_json_loads  # noqa: F401
    from os import close as unpatched_close  # noqa: F401
    from subprocess import Popen as unpatched_Popen  # noqa: F401  # nosec B404
    import sys as sys
    import threading as _threading  # noqa: F401

    from _ddtrace_internal._unpatched import loaded_modules as loaded_modules
    from _ddtrace_internal._unpatched import previous_loaded_modules as previous_loaded_modules
    from _ddtrace_internal._unpatched import threading_Event as threading_Event
    from _ddtrace_internal._unpatched import threading_Lock as threading_Lock
    from _ddtrace_internal._unpatched import threading_RLock as threading_RLock

    __all__ = ["_gc", "_threading", "unpatched_close", "unpatched_json_loads", "unpatched_open", "unpatched_Popen"]
else:
    sys.modules[__name__] = import_module("_ddtrace_internal._unpatched")

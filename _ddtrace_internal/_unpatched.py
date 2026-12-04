"""Extracted from dd-trace-py (``ddtrace/internal/_unpatched.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

# Acquire a reference to the open function from the builtins module. This is
# necessary to ensure that the open function can be used unpatched when required.
from builtins import open as unpatched_open  # noqa
from json import loads as unpatched_json_loads  # noqa

# Acquire a reference to the threading module. Some parts of the library (e.g.
# the profiler) might be enabled programmatically and therefore might end up
# getting a reference to the tracee's threading module. By storing a reference
# to the threading module used by ddtrace here, we make it easy for those parts
# to get a reference to the right threading module.
import threading as _threading  # noqa
import gc as _gc  # noqa
import sys

threading_Lock = _threading.Lock
threading_RLock = _threading.RLock
threading_Event = _threading.Event


previous_loaded_modules = frozenset(sys.modules.keys())
from subprocess import Popen as unpatched_Popen  # noqa # nosec B404
from os import close as unpatched_close  # noqa: F401, E402

# These names are re-exported for internal callers (e.g. ipc.py, profiling,
# appsec) that need unpatched builtins; listing them makes the re-exports
# explicit for mypy.
__all__ = [
    "_gc",
    "_threading",
    "unpatched_close",
    "unpatched_json_loads",
    "unpatched_open",
    "unpatched_Popen",
]

loaded_modules = frozenset(sys.modules.keys())
for module in previous_loaded_modules - loaded_modules:
    del sys.modules[module]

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
from typing import Any

threading_Lock = _threading.Lock
threading_RLock = _threading.RLock
threading_Event = _threading.Event


def __getattr__(name: str) -> Any:
    # The subprocess chain is expensive to import (~2-4 ms) and the only consumer
    # is ddtrace.appsec._utils.unpatching_popen, so it is deferred to first
    # attribute access instead of being paid on every `import ddtrace`.
    if name == "unpatched_Popen":
        from subprocess import Popen  # noqa # nosec B404

        globals()[name] = Popen
        return Popen
    if name == "unpatched_close":
        from os import close

        globals()[name] = close
        return close
    raise AttributeError("module %r has no attribute %r" % (__name__, name))

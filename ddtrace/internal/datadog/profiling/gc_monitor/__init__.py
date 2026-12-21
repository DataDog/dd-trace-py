from importlib import import_module
import sys


# _gc_monitor only builds where ddup does. See ../ddup/__init__.py for is_available and
# failure_msg: the profiler checks is_available before it starts the GC monitor.
is_available: bool = False
failure_msg: str = ""


try:
    _gc_monitor = sys.modules[f"{__name__}._gc_monitor"] = import_module(
        "_ddtrace_native.profiling.gc_monitor._gc_monitor"
    )
    from ._gc_monitor import *  # noqa: F403, F401

    is_available = True

except Exception as e:
    failure_msg = str(e)

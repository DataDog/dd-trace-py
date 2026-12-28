from importlib import import_module
import sys


# _gc_pause only builds where ddup does. See ../ddup/__init__.py for is_available and
# failure_msg: the GC Time collector checks is_available before it starts.
is_available: bool = False
failure_msg: str = ""


try:
    _gc_pause = sys.modules[f"{__name__}._gc_pause"] = import_module("_ddtrace_native.profiling.gc_pause._gc_pause")
    from ._gc_pause import *  # noqa: F403, F401

    is_available = True

except Exception as e:
    failure_msg = str(e)

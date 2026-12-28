from importlib import import_module
import sys


# See ../ddup/__init__.py for some discussion on the is_available attribute.
# This component is also loaded in ddtrace/settings/profiling.py
is_available = False
failure_msg = ""


try:
    _stack = sys.modules[f"{__name__}._stack"] = import_module("_ddtrace_native.profiling.stack._stack")
    from ._stack import *  # noqa: F403, F401  # type: ignore[assignment]

    is_available = True

except Exception as e:
    failure_msg = str(e)

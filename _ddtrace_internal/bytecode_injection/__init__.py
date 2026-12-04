"""Hook type and the hook-invocation bytecode template used by line coverage.

Extracted from dd-trace-py (``ddtrace/internal/bytecode_injection/__init__.py`` at
DataDog/dd-trace-py@ecd81cb2f51e6af73d15225c6292bdac1fadf07d). Only ``HookType`` and
``INJECTION_ASSEMBLY`` (the pre-3.15 branch) are ported. ``inject_hook``/``eject_hook`` and the
3.15 ``sys.monitoring`` machinery need ``wrapping`` -> ``threads`` -> the compiled
``_threads`` extension and stay in dd-trace-py.
"""

from typing import Any
from typing import Callable

from _ddtrace_internal.assembly import Assembly
from _ddtrace_internal.compat import is_at_least_py


HookType = Callable[[Any], Any]

if not is_at_least_py(3, 15):  # port-deviation: only the pre-3.15 (else) branch is ported
    # DEV: This is the bytecode equivalent of
    # >>> hook(arg)
    # Additionally, we must discard the return value (top of the stack) to restore
    # the stack to the state prior to the call.

    INJECTION_ASSEMBLY = Assembly()
    if is_at_least_py(3, 13):
        INJECTION_ASSEMBLY.parse(
            r"""
            load_const      {hook}
            push_null
            load_const      {arg}
            call            1
            pop_top
            """
        )
    elif is_at_least_py(3, 12):
        INJECTION_ASSEMBLY.parse(
            r"""
            push_null
            load_const      {hook}
            load_const      {arg}
            call            1
            pop_top
            """
        )
    elif is_at_least_py(3, 11):
        INJECTION_ASSEMBLY.parse(
            r"""
            push_null
            load_const      {hook}
            load_const      {arg}
            precall         1
            call            1
            pop_top
            """
        )
    else:
        INJECTION_ASSEMBLY.parse(
            r"""
            load_const      {hook}
            load_const      {arg}
            call_function   1
            pop_top
            """
        )

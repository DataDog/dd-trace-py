"""Bridge to ``_ddtrace_internal.bytecode_injection.core`` from the ``ddtrace-internal`` package.

The package module replaces this one in ``sys.modules`` at import time, so both import paths name the
same module object: one copy of its state, and patching either path patches both. ``import_module`` is
used rather than ``import a.b as c``, which can return a package attribute instead of the submodule
(``ddtrace.internal.settings.env`` is shadowed that way). The ``TYPE_CHECKING`` block only declares
the module's names for type checkers.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.bytecode_injection.core import ABSOLUTE_JUMPS as ABSOLUTE_JUMPS
    from _ddtrace_internal.bytecode_injection.core import BACKWARD_JUMPS as BACKWARD_JUMPS
    from _ddtrace_internal.bytecode_injection.core import CALL as CALL
    from _ddtrace_internal.bytecode_injection.core import EXTENDED_ARG as EXTENDED_ARG
    from _ddtrace_internal.bytecode_injection.core import FORWARD_JUMPS as FORWARD_JUMPS
    from _ddtrace_internal.bytecode_injection.core import IMPORT_FROM as IMPORT_FROM
    from _ddtrace_internal.bytecode_injection.core import IMPORT_NAME as IMPORT_NAME
    from _ddtrace_internal.bytecode_injection.core import JUMPS as JUMPS
    from _ddtrace_internal.bytecode_injection.core import LOAD_CONST as LOAD_CONST
    from _ddtrace_internal.bytecode_injection.core import POP_TOP as POP_TOP
    from _ddtrace_internal.bytecode_injection.core import CallbackType as CallbackType
    from _ddtrace_internal.bytecode_injection.core import InjectionContext as InjectionContext
    from _ddtrace_internal.bytecode_injection.core import _consume_signed_varint as _consume_signed_varint
    from _ddtrace_internal.bytecode_injection.core import _consume_varint as _consume_varint
    from _ddtrace_internal.bytecode_injection.core import (
        _generate_adjusted_location_data as _generate_adjusted_location_data,
    )
    from _ddtrace_internal.bytecode_injection.core import (
        _generate_adjusted_location_data_3_10 as _generate_adjusted_location_data_3_10,
    )
    from _ddtrace_internal.bytecode_injection.core import (
        _generate_adjusted_location_data_3_11 as _generate_adjusted_location_data_3_11,
    )
    from _ddtrace_internal.bytecode_injection.core import _generate_exception_table as _generate_exception_table
    from _ddtrace_internal.bytecode_injection.core import (
        _inject_invocation_nonrecursive as _inject_invocation_nonrecursive,
    )
    from _ddtrace_internal.bytecode_injection.core import inject_invocation as inject_invocation
    from _ddtrace_internal.bytecode_injection.core import is_python_3_10 as is_python_3_10
    from _ddtrace_internal.bytecode_injection.core import is_python_3_11 as is_python_3_11
    from _ddtrace_internal.bytecode_injection.core import to_varint as to_varint
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.bytecode_injection.core")

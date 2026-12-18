"""Bridge to ``_ddtrace_internal.assembly`` from the ``ddtrace-internal`` package.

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
    from _ddtrace_internal.assembly import Assembly as Assembly
    from _ddtrace_internal.assembly import BindOpArg as BindOpArg
    from _ddtrace_internal.assembly import ParsedLine as ParsedLine
    from _ddtrace_internal.assembly import relocate as relocate
    from _ddtrace_internal.assembly import transform_instruction as transform_instruction
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.assembly")

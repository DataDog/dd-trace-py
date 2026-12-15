"""Bridge to ``_ddtrace_internal.utils.paths`` from the ``ddtrace-internal`` package.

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
    from _ddtrace_internal.utils.paths import _CASE_INSENSITIVE as _CASE_INSENSITIVE
    from _ddtrace_internal.utils.paths import _SEP as _SEP
    from _ddtrace_internal.utils.paths import AnyPurePath as AnyPurePath
    from _ddtrace_internal.utils.paths import _starts_with as _starts_with
    from _ddtrace_internal.utils.paths import deepest_containing_root as deepest_containing_root
    from _ddtrace_internal.utils.paths import is_contained as is_contained
    from _ddtrace_internal.utils.paths import relative_parts as relative_parts
    from _ddtrace_internal.utils.paths import relative_path as relative_path
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.utils.paths")

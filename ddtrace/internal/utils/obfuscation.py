"""Bridge to ``_ddtrace_internal.utils.obfuscation`` from the ``ddtrace-internal`` package.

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
    from _ddtrace_internal.utils.obfuscation import _ARMOR_MARKERS as _ARMOR_MARKERS
    from _ddtrace_internal.utils.obfuscation import _RUNTIME_MODULE_PREFIXES as _RUNTIME_MODULE_PREFIXES
    from _ddtrace_internal.utils.obfuscation import ObfuscatedCodeError as ObfuscatedCodeError
    from _ddtrace_internal.utils.obfuscation import _is_runtime_object as _is_runtime_object
    from _ddtrace_internal.utils.obfuscation import is_obfuscated_code as is_obfuscated_code
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.utils.obfuscation")

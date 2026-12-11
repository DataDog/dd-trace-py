"""Bridge to ``_ddtrace_internal.utils.cache`` from the ``ddtrace-internal`` package.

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
    from _ddtrace_internal.utils.cache import WK as WK
    from _ddtrace_internal.utils.cache import WV as WV
    from _ddtrace_internal.utils.cache import CachedMethodDescriptor as CachedMethodDescriptor
    from _ddtrace_internal.utils.cache import F as F
    from _ddtrace_internal.utils.cache import IdentityWeakKeyDictionary as IdentityWeakKeyDictionary
    from _ddtrace_internal.utils.cache import M as M
    from _ddtrace_internal.utils.cache import T as T
    from _ddtrace_internal.utils.cache import cached as cached
    from _ddtrace_internal.utils.cache import cachedmethod as cachedmethod
    from _ddtrace_internal.utils.cache import callonce as callonce
    from _ddtrace_internal.utils.cache import is_not_void_function as is_not_void_function
    from _ddtrace_internal.utils.cache import miss as miss
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.utils.cache")

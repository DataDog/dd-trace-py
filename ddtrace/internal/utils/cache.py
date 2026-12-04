"""Bridge: this module *is* ``_ddtrace_internal.utils.cache``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from functools import lru_cache as lru_cache  # noqa: F401
    from functools import wraps as wraps  # noqa: F401
    from inspect import FullArgSpec as FullArgSpec  # noqa: F401
    from inspect import getfullargspec as getfullargspec  # noqa: F401
    from inspect import isgeneratorfunction as isgeneratorfunction  # noqa: F401

    from _ddtrace_internal.utils.cache import WK as WK  # noqa: F401
    from _ddtrace_internal.utils.cache import WV as WV  # noqa: F401
    from _ddtrace_internal.utils.cache import CachedMethodDescriptor as CachedMethodDescriptor  # noqa: F401
    from _ddtrace_internal.utils.cache import F as F  # noqa: F401
    from _ddtrace_internal.utils.cache import IdentityWeakKeyDictionary as IdentityWeakKeyDictionary  # noqa: F401
    from _ddtrace_internal.utils.cache import M as M  # noqa: F401
    from _ddtrace_internal.utils.cache import T as T  # noqa: F401
    from _ddtrace_internal.utils.cache import cached as cached  # noqa: F401
    from _ddtrace_internal.utils.cache import cachedmethod as cachedmethod  # noqa: F401
    from _ddtrace_internal.utils.cache import callonce as callonce  # noqa: F401
    from _ddtrace_internal.utils.cache import is_not_void_function as is_not_void_function  # noqa: F401
    from _ddtrace_internal.utils.cache import miss as miss  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.utils.cache")

"""Bridge to ``_ddtrace_internal.compat`` from the ``ddtrace-internal`` package.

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
    from functools import singledispatchmethod as singledispatchmethod

    from _ddtrace_internal.compat import MAX_PY as MAX_PY
    from _ddtrace_internal.compat import NEXT_MAX_PY as NEXT_MAX_PY
    from _ddtrace_internal.compat import NEXT_PY_UNSUPPORTED_MSG as NEXT_PY_UNSUPPORTED_MSG
    from _ddtrace_internal.compat import NO_EXCEPTION as NO_EXCEPTION
    from _ddtrace_internal.compat import PYTHON_VERSION_INFO as PYTHON_VERSION_INFO
    from _ddtrace_internal.compat import ExcInfoType as ExcInfoType
    from _ddtrace_internal.compat import NumericType as NumericType
    from _ddtrace_internal.compat import __getattr__ as __getattr__
    from _ddtrace_internal.compat import _singledispatchmethod_register as _singledispatchmethod_register
    from _ddtrace_internal.compat import ensure_binary as ensure_binary
    from _ddtrace_internal.compat import ensure_text as ensure_text
    from _ddtrace_internal.compat import ip_is_global as ip_is_global
    from _ddtrace_internal.compat import is_at_least_py as is_at_least_py
    from _ddtrace_internal.compat import is_at_most_py as is_at_most_py
    from _ddtrace_internal.compat import is_integer as is_integer
    from _ddtrace_internal.compat import is_supported_python_version as is_supported_python_version
    from _ddtrace_internal.compat import is_valid_ip as is_valid_ip
    from _ddtrace_internal.compat import is_wrapted as is_wrapted
    from _ddtrace_internal.compat import maybe_stringify as maybe_stringify
    from _ddtrace_internal.compat import wrapt_class as wrapt_class
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.compat")

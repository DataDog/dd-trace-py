"""Bridge: this module *is* ``_ddtrace_internal.wrapping.asyncs``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from types import CodeType as CodeType  # noqa: F401

    from _ddtrace_internal.assembly import Assembly as Assembly  # noqa: F401
    from _ddtrace_internal.compat import PYTHON_VERSION_INFO as PYTHON_VERSION_INFO  # noqa: F401
    from _ddtrace_internal.compat import is_at_least_py as is_at_least_py  # noqa: F401
    from _ddtrace_internal.wrapping.asyncs import ASYNC_GEN_ASSEMBLY as ASYNC_GEN_ASSEMBLY  # noqa: F401
    from _ddtrace_internal.wrapping.asyncs import ASYNC_HEAD_ASSEMBLY as ASYNC_HEAD_ASSEMBLY  # noqa: F401
    from _ddtrace_internal.wrapping.asyncs import COROUTINE_ASSEMBLY as COROUTINE_ASSEMBLY  # noqa: F401
    from _ddtrace_internal.wrapping.asyncs import (
        _ensure_common_constant_none as _ensure_common_constant_none,  # noqa: F401
    )
    from _ddtrace_internal.wrapping.asyncs import msg as msg  # noqa: F401
    from _ddtrace_internal.wrapping.asyncs import wrap_async as wrap_async  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.wrapping.asyncs")

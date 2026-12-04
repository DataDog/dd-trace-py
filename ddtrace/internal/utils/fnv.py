"""Bridge: this module *is* ``_ddtrace_internal.utils.fnv``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.utils.fnv import FNV1_64_INIT as FNV1_64_INIT  # noqa: F401
    from _ddtrace_internal.utils.fnv import FNV_64_PRIME as FNV_64_PRIME  # noqa: F401
    from _ddtrace_internal.utils.fnv import _get_byte as _get_byte  # noqa: F401
    from _ddtrace_internal.utils.fnv import fnv as fnv  # noqa: F401
    from _ddtrace_internal.utils.fnv import fnv1_64 as fnv1_64  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.utils.fnv")

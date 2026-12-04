"""Bridge: this module *is* ``_ddtrace_internal.utils.wrappers``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.compat import is_wrapted as is_wrapted  # noqa: F401
    from _ddtrace_internal.utils.wrappers import F as F  # noqa: F401
    from _ddtrace_internal.utils.wrappers import iswrapped as iswrapped  # noqa: F401
    from _ddtrace_internal.utils.wrappers import unwrap as unwrap  # noqa: F401
    from _ddtrace_internal.wrapping import is_wrapped as _dd_is_wrapped  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.utils.wrappers")

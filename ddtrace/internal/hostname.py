"""Bridge: this module *is* ``_ddtrace_internal.hostname``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.hostname import _hostname as _hostname  # noqa: F401
    from _ddtrace_internal.hostname import _reset as _reset  # noqa: F401
    from _ddtrace_internal.hostname import get_hostname as get_hostname  # noqa: F401
    from _ddtrace_internal.settings import env as env  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.hostname")

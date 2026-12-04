"""Bridge: this module *is* ``_ddtrace_internal.service``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal import forksafe as forksafe  # noqa: F401
    from _ddtrace_internal.service import Service as Service  # noqa: F401
    from _ddtrace_internal.service import ServiceStatus as ServiceStatus  # noqa: F401
    from _ddtrace_internal.service import ServiceStatusError as ServiceStatusError  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.service")

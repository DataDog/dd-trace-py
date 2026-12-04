"""Bridge: this module *is* ``_ddtrace_internal.endpoints``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Sequence as Sequence  # noqa: F401
    from time import monotonic as monotonic  # noqa: F401

    from _ddtrace_internal.endpoints import HttpEndPoint as HttpEndPoint  # noqa: F401
    from _ddtrace_internal.endpoints import HttpEndPointsCollection as HttpEndPointsCollection  # noqa: F401
    from _ddtrace_internal.endpoints import Singleton as Singleton  # noqa: F401
    from _ddtrace_internal.endpoints import endpoint_collection as endpoint_collection  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.endpoints")

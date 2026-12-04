"""Bridge: this module *is* ``_ddtrace_internal.periodic``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from time import monotonic as monotonic  # noqa: F401

    from _ddtrace_internal import forksafe as forksafe  # noqa: F401
    from _ddtrace_internal import service as service  # noqa: F401
    from _ddtrace_internal.periodic import AwakeablePeriodicService as AwakeablePeriodicService  # noqa: F401
    from _ddtrace_internal.periodic import Debouncer as Debouncer  # noqa: F401
    from _ddtrace_internal.periodic import (
        ForksafeAwakeablePeriodicService as ForksafeAwakeablePeriodicService,  # noqa: F401
    )
    from _ddtrace_internal.periodic import PeriodicService as PeriodicService  # noqa: F401
    from _ddtrace_internal.periodic import Timer as Timer  # noqa: F401
    from _ddtrace_internal.threads import PeriodicThread as PeriodicThread  # noqa: F401
    from _ddtrace_native._threads import PERIODIC_STOP as PERIODIC_STOP  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.periodic")

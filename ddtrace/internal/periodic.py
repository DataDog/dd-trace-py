"""Keep the legacy import path for :mod:`_ddtrace_internal.periodic`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from time import monotonic as monotonic
    import typing as typing

    from _ddtrace_internal.periodic import AwakeablePeriodicService as AwakeablePeriodicService
    from _ddtrace_internal.periodic import Debouncer as Debouncer
    from _ddtrace_internal.periodic import ForksafeAwakeablePeriodicService as ForksafeAwakeablePeriodicService
    from _ddtrace_internal.periodic import PeriodicService as PeriodicService
    from _ddtrace_internal.periodic import Timer as Timer

    from ddtrace.internal import forksafe as forksafe
    from ddtrace.internal import service as service
    from ddtrace.internal.native._threads import PERIODIC_STOP as PERIODIC_STOP
    from ddtrace.internal.threads import PeriodicThread as PeriodicThread
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.periodic")

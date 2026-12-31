"""Keep the legacy import path and constructors of :mod:`_datadog_profiling.collector.threading`."""

from _datadog_profiling.collector import threading as _shared

from ddtrace.internal.profiling.legacy_api import LegacyClassMeta
from ddtrace.internal.profiling.legacy_api import LegacyLockCollector
from ddtrace.internal.profiling.legacy_api import module_getattr


class ThreadingLockCollector(LegacyLockCollector, _shared.ThreadingLockCollector, metaclass=LegacyClassMeta):
    """Record threading.Lock usage."""

    _legacy_base = _shared.ThreadingLockCollector


class ThreadingRLockCollector(LegacyLockCollector, _shared.ThreadingRLockCollector, metaclass=LegacyClassMeta):
    """Record threading.RLock usage."""

    _legacy_base = _shared.ThreadingRLockCollector


class ThreadingSemaphoreCollector(LegacyLockCollector, _shared.ThreadingSemaphoreCollector, metaclass=LegacyClassMeta):
    """Record threading.Semaphore usage."""

    _legacy_base = _shared.ThreadingSemaphoreCollector


class ThreadingBoundedSemaphoreCollector(
    LegacyLockCollector, _shared.ThreadingBoundedSemaphoreCollector, metaclass=LegacyClassMeta
):
    """Record threading.BoundedSemaphore usage."""

    _legacy_base = _shared.ThreadingBoundedSemaphoreCollector


class ThreadingConditionCollector(LegacyLockCollector, _shared.ThreadingConditionCollector, metaclass=LegacyClassMeta):
    """Record threading.Condition usage."""

    _legacy_base = _shared.ThreadingConditionCollector


__getattr__ = module_getattr(__name__, _shared)

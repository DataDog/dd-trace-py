"""Keep the legacy import path and constructors of :mod:`_datadog_profiling.collector.asyncio`."""

from _datadog_profiling.collector import asyncio as _shared

from ddtrace.internal.profiling.legacy_api import LegacyClassMeta
from ddtrace.internal.profiling.legacy_api import LegacyLockCollector
from ddtrace.internal.profiling.legacy_api import module_getattr


class AsyncioLockCollector(LegacyLockCollector, _shared.AsyncioLockCollector, metaclass=LegacyClassMeta):
    """Record asyncio.Lock usage."""

    _legacy_base = _shared.AsyncioLockCollector


class AsyncioSemaphoreCollector(LegacyLockCollector, _shared.AsyncioSemaphoreCollector, metaclass=LegacyClassMeta):
    """Record asyncio.Semaphore usage."""

    _legacy_base = _shared.AsyncioSemaphoreCollector


class AsyncioBoundedSemaphoreCollector(
    LegacyLockCollector, _shared.AsyncioBoundedSemaphoreCollector, metaclass=LegacyClassMeta
):
    """Record asyncio.BoundedSemaphore usage."""

    _legacy_base = _shared.AsyncioBoundedSemaphoreCollector


class AsyncioConditionCollector(LegacyLockCollector, _shared.AsyncioConditionCollector, metaclass=LegacyClassMeta):
    """Record asyncio.Condition usage."""

    _legacy_base = _shared.AsyncioConditionCollector


__getattr__ = module_getattr(__name__, _shared)

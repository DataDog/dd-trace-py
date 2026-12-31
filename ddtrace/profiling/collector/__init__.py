"""Keep the legacy import path for :mod:`_datadog_profiling.collector`.

The stack, threading and asyncio submodules are ddtrace's: they keep the constructors that take the
tracer. Every other submodule is the datadog-profiling module.
"""

from importlib import import_module
from typing import Any

from _datadog_profiling import collector as _shared
from _datadog_profiling.collector import CaptureSampler as CaptureSampler
from _datadog_profiling.collector import CaptureSamplerCollector as CaptureSamplerCollector
from _datadog_profiling.collector import Collector as Collector
from _datadog_profiling.collector import CollectorError as CollectorError
from _datadog_profiling.collector import CollectorUnavailable as CollectorUnavailable

from ddtrace.internal.datadog.profiling._aliases import install_profiling_aliases
from ddtrace.internal.profiling.legacy_api import module_getattr


install_profiling_aliases()

_LEGACY_SUBMODULES = frozenset({"asyncio", "stack", "threading"})

_shared_getattr = module_getattr(__name__, _shared)


def __getattr__(name: str) -> Any:
    # The datadog-profiling package has its own submodules of these names.
    if name in _LEGACY_SUBMODULES:
        return import_module(f"{__name__}.{name}")
    return _shared_getattr(name)


# `from ddtrace.profiling.collector import _memalloc` worked without importing it first. It names a ddtrace-native
# module, so bind it here.
try:
    import_module(f"{__name__}._memalloc")
except ImportError:
    pass

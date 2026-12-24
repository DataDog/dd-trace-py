"""Keep the legacy import path for :mod:`_datadog_profiling.collector`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING

from ddtrace.internal.datadog.profiling._aliases import install_profiling_aliases


if TYPE_CHECKING:
    from _datadog_profiling.collector import Collector as Collector
    from _datadog_profiling.collector import CollectorError as CollectorError
    from _datadog_profiling.collector import CollectorUnavailable as CollectorUnavailable
    from _datadog_profiling.collector import _task as _task
    from _datadog_profiling.collector import threading as threading
else:
    install_profiling_aliases()
    sys.modules[__name__] = import_module("_datadog_profiling.collector")
    # `from ddtrace.profiling.collector import _memalloc` looks the name up on the shared package, which has no such
    # submodule. Importing the legacy name through the aliases binds it there, as importing it first would.
    try:
        import_module(f"{__name__}._memalloc")
    except ImportError:
        pass

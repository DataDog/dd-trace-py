"""Keep the legacy import path for :mod:`_datadog_profiling.internal.ddup`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING

from ddtrace.internal.datadog.profiling._aliases import install_profiling_aliases


if TYPE_CHECKING:
    from _datadog_profiling.internal.ddup import failure_msg as failure_msg
    from _datadog_profiling.internal.ddup import is_available as is_available
else:
    try:
        shared = import_module("_datadog_profiling.internal.ddup")
    except ImportError as e:
        # datadog-profiling is not installed on Windows. Report the profiler unavailable, as without its extensions.
        is_available = False
        failure_msg = str(e)
    else:
        install_profiling_aliases()
        sys.modules[__name__] = shared

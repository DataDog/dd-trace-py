"""Keep the legacy import path for :mod:`_datadog_profiling.internal.ddup`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING

from ddtrace.internal.datadog.profiling._aliases import install_profiling_aliases


if TYPE_CHECKING:
    from _datadog_profiling.internal.ddup import failure_msg as failure_msg
    from _datadog_profiling.internal.ddup import is_available as is_available
else:
    install_profiling_aliases()
    sys.modules[__name__] = import_module("_datadog_profiling.internal.ddup")

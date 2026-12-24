"""Keep the legacy import path for :mod:`_datadog_profiling.settings`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from _datadog_profiling.settings import _is_platform_supported as _is_platform_supported
    from _datadog_profiling.settings import _should_arm as _should_arm
    from _datadog_profiling.settings import config as config
    from _datadog_profiling.settings import config_str as config_str
    from _datadog_profiling.settings import exception_is_available as exception_is_available
    from _datadog_profiling.settings import heap_sample_size_for_total_memory as heap_sample_size_for_total_memory
    from _datadog_profiling.settings import stack_is_available as stack_is_available
else:
    sys.modules[__name__] = import_module("_datadog_profiling.settings")

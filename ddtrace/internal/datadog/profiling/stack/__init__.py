"""Keep the legacy import path for :mod:`_datadog_profiling.internal.stack`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING

from ddtrace.internal.datadog.profiling._aliases import install_profiling_aliases


if TYPE_CHECKING:
    from _datadog_profiling.internal.stack import *  # noqa: F403
else:
    install_profiling_aliases()
    sys.modules[__name__] = import_module("_datadog_profiling.internal.stack")

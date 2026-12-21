"""Keep the legacy import path for :mod:`_datadog_profiling.internal.util`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from _datadog_profiling.internal.util import *  # noqa: F403
else:
    sys.modules[__name__] = import_module("_datadog_profiling.internal.util")

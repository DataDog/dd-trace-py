"""Keep the legacy import path for :mod:`_ddtrace_internal.settings._core`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from _ddtrace_internal.settings._core import FLEET_CONFIG as FLEET_CONFIG
    from _ddtrace_internal.settings._core import FLEET_CONFIG_IDS as FLEET_CONFIG_IDS
    from _ddtrace_internal.settings._core import LOCAL_CONFIG as LOCAL_CONFIG
    from _ddtrace_internal.settings._core import DDConfig as DDConfig
    from _ddtrace_internal.settings._core import ValueSource as ValueSource
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.settings._core")

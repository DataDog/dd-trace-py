"""Keep the legacy import path for :mod:`_ddtrace_internal.settings.third_party`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from _ddtrace_internal.settings.third_party import ThirdPartyDetectionConfig as ThirdPartyDetectionConfig
    from _ddtrace_internal.settings.third_party import config as config
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.settings.third_party")

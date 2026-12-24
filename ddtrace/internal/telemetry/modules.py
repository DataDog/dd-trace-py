"""Keep the legacy import path for :mod:`_ddtrace_internal.telemetry.modules`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import sys as sys

    from _ddtrace_internal.telemetry.modules import get_newly_imported_modules as get_newly_imported_modules
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry.modules")

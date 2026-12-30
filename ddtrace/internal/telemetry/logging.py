"""Keep the legacy import path for :mod:`_ddtrace_internal.telemetry.logging`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import logging as logging
    import os as os
    import re as re
    from typing import Any as Any
    from typing import Protocol as Protocol
    from typing import Union as Union

    from _ddtrace_internal.telemetry.logging import _SKIPPED_SUFFIX as _SKIPPED_SUFFIX
    from _ddtrace_internal.telemetry.logging import DDTelemetryErrorHandler as DDTelemetryErrorHandler
    from _ddtrace_internal.telemetry.logging import _TelemetryErrorWriter as _TelemetryErrorWriter
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry.logging")

"""Keep the legacy import path for :mod:`_ddtrace_internal.telemetry.noop_writer`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from typing import Any as Any
    from typing import Callable as Callable
    from typing import Optional as Optional
    from typing import Union as Union

    from _ddtrace_internal.telemetry.noop_writer import NoOpTelemetryWriter as NoOpTelemetryWriter
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry.noop_writer")

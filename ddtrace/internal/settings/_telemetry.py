"""Keep the legacy import path for :mod:`_ddtrace_internal.settings._telemetry`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    import sys as sys
    import typing as t  # noqa: F401

    from _ddtrace_internal.settings._telemetry import TelemetryConfig as TelemetryConfig
    from _ddtrace_internal.settings._telemetry import config as config

    from ddtrace.internal.settings._core import DDConfig as DDConfig
    from ddtrace.internal.settings._inferred_base_service import detect_service as detect_service
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.settings._telemetry")

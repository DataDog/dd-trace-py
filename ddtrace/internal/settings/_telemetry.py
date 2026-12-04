"""Bridge: this module *is* ``_ddtrace_internal.settings._telemetry``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.settings._core import DDConfig as DDConfig  # noqa: F401
    from _ddtrace_internal.settings._inferred_base_service import detect_service as detect_service  # noqa: F401
    from _ddtrace_internal.settings._telemetry import TelemetryConfig as TelemetryConfig  # noqa: F401
    from _ddtrace_internal.settings._telemetry import config as config  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.settings._telemetry")

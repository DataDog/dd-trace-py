"""Bridge: this module *is* ``_ddtrace_internal.telemetry.logging``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_internal.telemetry.logging import _SKIPPED_SUFFIX as _SKIPPED_SUFFIX  # noqa: F401
    from _ddtrace_internal.telemetry.logging import DDTelemetryErrorHandler as DDTelemetryErrorHandler  # noqa: F401
    from _ddtrace_internal.telemetry.logging import _TelemetryErrorWriter as _TelemetryErrorWriter  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry.logging")

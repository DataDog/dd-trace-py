"""Bridge: this module *is* ``_ddtrace_internal.telemetry.constants``.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from enum import Enum as Enum  # noqa: F401

    from _ddtrace_internal.telemetry.constants import TELEMETRY_APM_PRODUCT as TELEMETRY_APM_PRODUCT  # noqa: F401
    from _ddtrace_internal.telemetry.constants import TELEMETRY_EVENT_TYPE as TELEMETRY_EVENT_TYPE  # noqa: F401
    from _ddtrace_internal.telemetry.constants import TELEMETRY_LOG_LEVEL as TELEMETRY_LOG_LEVEL  # noqa: F401
    from _ddtrace_internal.telemetry.constants import TELEMETRY_NAMESPACE as TELEMETRY_NAMESPACE  # noqa: F401
    from _ddtrace_internal.telemetry.constants import MetricTagType as MetricTagType  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry.constants")

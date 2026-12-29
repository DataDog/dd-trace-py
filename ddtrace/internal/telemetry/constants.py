"""Keep the legacy import path for :mod:`_ddtrace_internal.telemetry.constants`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from enum import Enum as Enum
    from typing import Optional as Optional

    from _ddtrace_internal.telemetry.constants import TELEMETRY_APM_PRODUCT as TELEMETRY_APM_PRODUCT
    from _ddtrace_internal.telemetry.constants import TELEMETRY_EVENT_TYPE as TELEMETRY_EVENT_TYPE
    from _ddtrace_internal.telemetry.constants import TELEMETRY_LOG_LEVEL as TELEMETRY_LOG_LEVEL
    from _ddtrace_internal.telemetry.constants import TELEMETRY_NAMESPACE as TELEMETRY_NAMESPACE
    from _ddtrace_internal.telemetry.constants import MetricTagType as MetricTagType
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry.constants")

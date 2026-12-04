"""Bridge: this module *is* ``_ddtrace_internal.telemetry.metrics``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from enum import Enum as Enum  # noqa: F401

    from _ddtrace_internal import forksafe as forksafe  # noqa: F401
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.telemetry.constants import TELEMETRY_NAMESPACE as TELEMETRY_NAMESPACE  # noqa: F401
    from _ddtrace_internal.telemetry.constants import MetricTagType as MetricTagType  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import _NATIVE_METRIC_ENUMS as _NATIVE_METRIC_ENUMS  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import _NOOP_WORKER as _NOOP_WORKER  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import MetricRecorder as MetricRecorder  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import _active_worker as _active_worker  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import _active_writer as _active_writer  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import _bind_metric_recorders as _bind_metric_recorders  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import _convert_metric_tags as _convert_metric_tags  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import _metric_recorders as _metric_recorders  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import _native_metric_enums as _native_metric_enums  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import _NoopWorker as _NoopWorker  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import _PendingWorker as _PendingWorker  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import _recorder_lock as _recorder_lock  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import _RecorderKey as _RecorderKey  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import _unbind_metric_recorders as _unbind_metric_recorders  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import get_metric_recorder as get_metric_recorder  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import log as log  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import register_metric_context as register_metric_context  # noqa: F401
    from _ddtrace_native import MetricContext as MetricContext  # noqa: F401
    from _ddtrace_native import TelemetryWorker as TelemetryWorker  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry.metrics")

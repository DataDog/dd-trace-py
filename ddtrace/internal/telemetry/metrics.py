"""Keep the legacy import path for :mod:`_ddtrace_internal.telemetry.metrics`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from enum import Enum as Enum
    from typing import Any as Any
    from typing import Optional as Optional
    from typing import Union as Union
    import weakref as weakref

    from _ddtrace_internal.telemetry.metrics import _NATIVE_METRIC_ENUMS as _NATIVE_METRIC_ENUMS
    from _ddtrace_internal.telemetry.metrics import _NOOP_WORKER as _NOOP_WORKER
    from _ddtrace_internal.telemetry.metrics import MetricRecorder as MetricRecorder
    from _ddtrace_internal.telemetry.metrics import _active_worker as _active_worker
    from _ddtrace_internal.telemetry.metrics import _active_writer as _active_writer
    from _ddtrace_internal.telemetry.metrics import _bind_metric_recorders as _bind_metric_recorders
    from _ddtrace_internal.telemetry.metrics import _convert_metric_tags as _convert_metric_tags
    from _ddtrace_internal.telemetry.metrics import _metric_recorders as _metric_recorders
    from _ddtrace_internal.telemetry.metrics import _native_metric_enums as _native_metric_enums
    from _ddtrace_internal.telemetry.metrics import _NoopWorker as _NoopWorker
    from _ddtrace_internal.telemetry.metrics import _PendingWorker as _PendingWorker
    from _ddtrace_internal.telemetry.metrics import _recorder_lock as _recorder_lock
    from _ddtrace_internal.telemetry.metrics import _RecorderKey as _RecorderKey
    from _ddtrace_internal.telemetry.metrics import _unbind_metric_recorders as _unbind_metric_recorders
    from _ddtrace_internal.telemetry.metrics import get_metric_recorder as get_metric_recorder
    from _ddtrace_internal.telemetry.metrics import log as log
    from _ddtrace_internal.telemetry.metrics import register_metric_context as register_metric_context

    from ddtrace.internal import forksafe as forksafe
    from ddtrace.internal.logger import get_logger as get_logger
    from ddtrace.internal.native import MetricContext as MetricContext
    from ddtrace.internal.native import TelemetryWorker as TelemetryWorker

    from .constants import TELEMETRY_NAMESPACE as TELEMETRY_NAMESPACE
    from .constants import MetricTagType as MetricTagType
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry.metrics")

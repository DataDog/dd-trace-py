"""Keep the legacy import path for :mod:`_ddtrace_internal.telemetry.writer`."""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections import deque as deque
    import itertools as itertools
    import logging as logging
    import os as os
    import traceback as traceback
    from types import CodeType as CodeType
    from types import FrameType as FrameType
    from types import TracebackType as TracebackType
    from typing import Any as Any
    from typing import Callable as Callable
    from typing import Optional as Optional
    from typing import Union as Union
    import weakref as weakref

    from _ddtrace_internal.telemetry.writer import _NATIVE_TELEMETRY_ENUMS as _NATIVE_TELEMETRY_ENUMS
    from _ddtrace_internal.telemetry.writer import _PASSTHROUGH_CODES as _PASSTHROUGH_CODES
    from _ddtrace_internal.telemetry.writer import AGENTLESS_ENDPOINT_DATAD0G as AGENTLESS_ENDPOINT_DATAD0G
    from _ddtrace_internal.telemetry.writer import AGENTLESS_ENDPOINT_EU as AGENTLESS_ENDPOINT_EU
    from _ddtrace_internal.telemetry.writer import LogData as LogData
    from _ddtrace_internal.telemetry.writer import TelemetryWriter as TelemetryWriter
    from _ddtrace_internal.telemetry.writer import _agentless_endpoint_url as _agentless_endpoint_url
    from _ddtrace_internal.telemetry.writer import _blamed_code as _blamed_code
    from _ddtrace_internal.telemetry.writer import _config_value_to_str as _config_value_to_str
    from _ddtrace_internal.telemetry.writer import _forwards_the_call as _forwards_the_call
    from _ddtrace_internal.telemetry.writer import _native_telemetry_enums as _native_telemetry_enums
    from _ddtrace_internal.telemetry.writer import _TelemetryDependencyCollector as _TelemetryDependencyCollector
    from _ddtrace_internal.telemetry.writer import log as log

    from ddtrace.internal import atexit as atexit
    from ddtrace.internal import excepthook as excepthook
    from ddtrace.internal import forksafe as forksafe
    from ddtrace.internal.endpoints import HttpEndPoint as HttpEndPoint
    from ddtrace.internal.endpoints import endpoint_collection as endpoint_collection
    from ddtrace.internal.logger import get_logger as get_logger
    from ddtrace.internal.native import MetricContext as MetricContext
    from ddtrace.internal.native import TelemetryWorker as TelemetryWorker
    from ddtrace.internal.packages import is_user_code as is_user_code
    from ddtrace.internal.serverless import supports_runtime_identity_refresh as supports_runtime_identity_refresh
    from ddtrace.internal.settings._agent import config as agent_config  # noqa: F401
    from ddtrace.internal.settings._agentless import config as agentless_config  # noqa: F401
    from ddtrace.internal.settings._telemetry import config as config
    from ddtrace.internal.telemetry.inputs import endpoint_collection_enabled as endpoint_collection_enabled
    from ddtrace.internal.telemetry.inputs import endpoint_collection_limit as endpoint_collection_limit
    from ddtrace.internal.telemetry.inputs import get_integration as get_integration
    from ddtrace.internal.telemetry.inputs import get_library as get_library
    from ddtrace.internal.telemetry.inputs import is_library_code as is_library_code
    from ddtrace.internal.telemetry.inputs import load_attribution as load_attribution

    from .._runtime_id import get_ancestor_runtime_id as get_ancestor_runtime_id
    from .._runtime_id import get_parent_runtime_id as get_parent_runtime_id
    from .._runtime_id import get_runtime_id as get_runtime_id
    from .._runtime_id import on_runtime_identity_refresh as on_runtime_identity_refresh
    from .._runtime_id import remove_runtime_identity_refresh as remove_runtime_identity_refresh
    from ..native_exceptions import is_panic_exception as is_panic_exception
    from ..periodic import PeriodicService as PeriodicService
    from ..utils.formats import get_test_session_token as get_test_session_token
    from .constants import TELEMETRY_LOG_LEVEL as TELEMETRY_LOG_LEVEL
    from .constants import TELEMETRY_NAMESPACE as TELEMETRY_NAMESPACE
    from .constants import MetricTagType as MetricTagType
    from .data import get_application as get_application
    from .data import get_host_info as get_host_info
    from .data import get_python_config_vars as get_python_config_vars
    from .dependency_tracker import DependencyTracker as DependencyTracker
    from .logging import DDTelemetryErrorHandler as DDTelemetryErrorHandler
    from .metrics import _bind_metric_recorders as _bind_metric_recorders
    from .metrics import _convert_metric_tags as _convert_metric_tags
    from .metrics import _unbind_metric_recorders as _unbind_metric_recorders
    from .metrics import register_metric_context as register_metric_context
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry.writer")

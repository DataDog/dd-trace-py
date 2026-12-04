"""Bridge: this module *is* ``_ddtrace_internal.telemetry.writer``, from the extracted ``ddtrace-internal`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from collections import deque as deque  # noqa: F401
    from types import CodeType as CodeType  # noqa: F401
    from types import FrameType as FrameType  # noqa: F401
    from types import TracebackType as TracebackType  # noqa: F401

    from _ddtrace_internal._runtime_id import get_ancestor_runtime_id as get_ancestor_runtime_id  # noqa: F401
    from _ddtrace_internal._runtime_id import get_parent_runtime_id as get_parent_runtime_id  # noqa: F401
    from _ddtrace_internal._runtime_id import get_runtime_id as get_runtime_id  # noqa: F401
    from _ddtrace_internal._runtime_id import on_runtime_identity_refresh as on_runtime_identity_refresh  # noqa: F401
    from _ddtrace_internal._runtime_id import (
        remove_runtime_identity_refresh as remove_runtime_identity_refresh,  # noqa: F401
    )
    from _ddtrace_internal.endpoints import HttpEndPoint as HttpEndPoint  # noqa: F401
    from _ddtrace_internal.endpoints import endpoint_collection as endpoint_collection  # noqa: F401
    from _ddtrace_internal.logger import get_logger as get_logger  # noqa: F401
    from _ddtrace_internal.native_exceptions import is_panic_exception as is_panic_exception  # noqa: F401
    from _ddtrace_internal.packages import is_user_code as is_user_code  # noqa: F401
    from _ddtrace_internal.periodic import PeriodicService as PeriodicService  # noqa: F401
    from _ddtrace_internal.serverless import in_aws_lambda_microvm as in_aws_lambda_microvm  # noqa: F401
    from _ddtrace_internal.settings._agent import config as agent_config  # noqa: F401
    from _ddtrace_internal.settings._agentless import config as agentless_config  # noqa: F401
    from _ddtrace_internal.settings._telemetry import config as config  # noqa: F401
    from _ddtrace_internal.telemetry.constants import TELEMETRY_LOG_LEVEL as TELEMETRY_LOG_LEVEL  # noqa: F401
    from _ddtrace_internal.telemetry.constants import TELEMETRY_NAMESPACE as TELEMETRY_NAMESPACE  # noqa: F401
    from _ddtrace_internal.telemetry.constants import MetricTagType as MetricTagType  # noqa: F401
    from _ddtrace_internal.telemetry.data import get_application as get_application  # noqa: F401
    from _ddtrace_internal.telemetry.data import get_host_info as get_host_info  # noqa: F401
    from _ddtrace_internal.telemetry.data import get_python_config_vars as get_python_config_vars  # noqa: F401
    from _ddtrace_internal.telemetry.dependency_tracker import DependencyTracker as DependencyTracker  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import (
        endpoint_collection_enabled as endpoint_collection_enabled,  # noqa: F401
    )
    from _ddtrace_internal.telemetry.inputs import endpoint_collection_limit as endpoint_collection_limit  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import get_integration as get_integration  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import get_library as get_library  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import is_library_code as is_library_code  # noqa: F401
    from _ddtrace_internal.telemetry.inputs import load_attribution as load_attribution  # noqa: F401
    from _ddtrace_internal.telemetry.logging import DDTelemetryErrorHandler as DDTelemetryErrorHandler  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import _bind_metric_recorders as _bind_metric_recorders  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import _convert_metric_tags as _convert_metric_tags  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import _unbind_metric_recorders as _unbind_metric_recorders  # noqa: F401
    from _ddtrace_internal.telemetry.metrics import register_metric_context as register_metric_context  # noqa: F401
    from _ddtrace_internal.telemetry.writer import _NATIVE_TELEMETRY_ENUMS as _NATIVE_TELEMETRY_ENUMS  # noqa: F401
    from _ddtrace_internal.telemetry.writer import _PASSTHROUGH_CODES as _PASSTHROUGH_CODES  # noqa: F401
    from _ddtrace_internal.telemetry.writer import (
        AGENTLESS_ENDPOINT_DATAD0G as AGENTLESS_ENDPOINT_DATAD0G,  # noqa: F401
    )
    from _ddtrace_internal.telemetry.writer import AGENTLESS_ENDPOINT_EU as AGENTLESS_ENDPOINT_EU  # noqa: F401
    from _ddtrace_internal.telemetry.writer import LogData as LogData  # noqa: F401
    from _ddtrace_internal.telemetry.writer import TelemetryWriter as TelemetryWriter  # noqa: F401
    from _ddtrace_internal.telemetry.writer import _agentless_endpoint_url as _agentless_endpoint_url  # noqa: F401
    from _ddtrace_internal.telemetry.writer import _blamed_code as _blamed_code  # noqa: F401
    from _ddtrace_internal.telemetry.writer import _config_value_to_str as _config_value_to_str  # noqa: F401
    from _ddtrace_internal.telemetry.writer import _forwards_the_call as _forwards_the_call  # noqa: F401
    from _ddtrace_internal.telemetry.writer import _native_telemetry_enums as _native_telemetry_enums  # noqa: F401
    from _ddtrace_internal.telemetry.writer import (
        _TelemetryDependencyCollector as _TelemetryDependencyCollector,  # noqa: F401
    )
    from _ddtrace_internal.telemetry.writer import log as log  # noqa: F401
    from _ddtrace_internal.utils.formats import get_test_session_token as get_test_session_token  # noqa: F401
    from _ddtrace_native import MetricContext as MetricContext  # noqa: F401
    from _ddtrace_native import TelemetryWorker as TelemetryWorker  # noqa: F401
    from internal import atexit as atexit  # noqa: F401
    from internal import excepthook as excepthook  # noqa: F401
    from internal import forksafe as forksafe  # noqa: F401
else:
    sys.modules[__name__] = import_module("_ddtrace_internal.telemetry.writer")

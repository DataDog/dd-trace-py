"""Bridge: this module *is* ``_ddtrace_native``, from the extracted ``ddtrace-native`` package.

At runtime the module object is replaced by the package module, so there is a single copy of its
state and tests may patch either path. The ``TYPE_CHECKING`` block only tells static tools what it exports.

The compiled submodules are registered under their historic ``ddtrace.internal.native.*`` names before the swap:
importing them through the swapped package's ``__path__`` would load a second copy of each extension (PyO3 refuses to
initialize ``_native`` twice in a process). ``_threads.py`` and ``_msgpack.py`` stay only for static tools.
"""

from importlib import import_module
import sys
from typing import TYPE_CHECKING


if TYPE_CHECKING:  # pragma: no cover
    from _ddtrace_native._native import AgentError as AgentError  # noqa: F401
    from _ddtrace_native._native import AgentResponse as AgentResponse  # noqa: F401
    from _ddtrace_native._native import BuilderError as BuilderError  # noqa: F401
    from _ddtrace_native._native import ConfigurationOrigin as ConfigurationOrigin  # noqa: F401
    from _ddtrace_native._native import ConnectionFailedError as ConnectionFailedError  # noqa: F401
    from _ddtrace_native._native import DDSketch as DDSketch  # noqa: F401
    from _ddtrace_native._native import DebuggerResponse as DebuggerResponse  # noqa: F401
    from _ddtrace_native._native import DebuggerSender as DebuggerSender  # noqa: F401
    from _ddtrace_native._native import DebuggerSenderError as DebuggerSenderError  # noqa: F401
    from _ddtrace_native._native import DebuggerTrackType as DebuggerTrackType  # noqa: F401
    from _ddtrace_native._native import DeserializationError as DeserializationError  # noqa: F401
    from _ddtrace_native._native import HTTPClient as HTTPClient  # noqa: F401
    from _ddtrace_native._native import HttpClientError as HttpClientError  # noqa: F401
    from _ddtrace_native._native import HttpIoError as HttpIoError  # noqa: F401
    from _ddtrace_native._native import HttpResponse as HttpResponse  # noqa: F401
    from _ddtrace_native._native import InvalidConfigError as InvalidConfigError  # noqa: F401
    from _ddtrace_native._native import IoError as IoError  # noqa: F401
    from _ddtrace_native._native import LogLevel as LogLevel  # noqa: F401
    from _ddtrace_native._native import MetricContext as MetricContext  # noqa: F401
    from _ddtrace_native._native import MetricNamespace as MetricNamespace  # noqa: F401
    from _ddtrace_native._native import MetricType as MetricType  # noqa: F401
    from _ddtrace_native._native import NetworkError as NetworkError  # noqa: F401
    from _ddtrace_native._native import PyConfigurator as PyConfigurator  # noqa: F401
    from _ddtrace_native._native import PyTracerMetadata as PyTracerMetadata  # noqa: F401
    from _ddtrace_native._native import RemoteConfigCapabilities as RemoteConfigCapabilities  # noqa: F401
    from _ddtrace_native._native import RemoteConfigChange as RemoteConfigChange  # noqa: F401
    from _ddtrace_native._native import RemoteConfigClient as RemoteConfigClient  # noqa: F401
    from _ddtrace_native._native import RemoteConfigProduct as RemoteConfigProduct  # noqa: F401
    from _ddtrace_native._native import RemoteConfigReader as RemoteConfigReader  # noqa: F401
    from _ddtrace_native._native import RequestError as RequestError  # noqa: F401
    from _ddtrace_native._native import RequestFailedError as RequestFailedError  # noqa: F401
    from _ddtrace_native._native import SerializationError as SerializationError  # noqa: F401
    from _ddtrace_native._native import SharedRuntime as SharedRuntime  # noqa: F401
    from _ddtrace_native._native import SymDBSender as SymDBSender  # noqa: F401
    from _ddtrace_native._native import TelemetryWorker as TelemetryWorker  # noqa: F401
    from _ddtrace_native._native import TimedOutError as TimedOutError  # noqa: F401
    from _ddtrace_native._native import TraceBuffer as TraceBuffer  # noqa: F401
    from _ddtrace_native._native import TraceExporter as TraceExporter  # noqa: F401
    from _ddtrace_native._native import TraceExporterBuilder as TraceExporterBuilder  # noqa: F401
    from _ddtrace_native._native import config as config  # noqa: F401
    from _ddtrace_native._native import ffe as ffe  # noqa: F401
    from _ddtrace_native._native import generate_128bit_trace_id as generate_128bit_trace_id  # noqa: F401
    from _ddtrace_native._native import list_distributions as list_distributions  # noqa: F401
    from _ddtrace_native._native import logger as logger  # noqa: F401
    from _ddtrace_native._native import process_metrics as process_metrics  # noqa: F401
    from _ddtrace_native._native import rand64bits as rand64bits  # noqa: F401
    from _ddtrace_native._native import read_distribution as read_distribution  # noqa: F401
    from _ddtrace_native._native import scan_distributions as scan_distributions  # noqa: F401
    from _ddtrace_native._native import seed as seed  # noqa: F401
    from _ddtrace_native._native import store_metadata as store_metadata  # noqa: F401
    from _ddtrace_native._native import total_memory_bytes as total_memory_bytes  # noqa: F401
    from _ddtrace_native._native import uuid4 as uuid4  # noqa: F401
else:
    for _submodule in ("_native", "_threads", "_msgpack"):
        sys.modules[f"{__name__}.{_submodule}"] = import_module(f"_ddtrace_native.{_submodule}")
    sys.modules[__name__] = import_module("_ddtrace_native")

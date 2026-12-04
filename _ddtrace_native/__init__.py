"""Native extensions shared by dd-trace-py: ``_native`` (Rust), ``_threads`` (C++), ``_msgpack`` (Cython).

The package re-exports ``_native`` like ``ddtrace.internal.native`` does, so modules ported from
dd-trace-py import from it verbatim.

Extracted from dd-trace-py (``ddtrace/internal/native/__init__.py`` at
DataDog/dd-trace-py@bb17dd805449f8bdbf1d51b0341b9772ca38eea9).
"""

__version__ = "0.0.0"  # port-deviation: the package template's version attribute

from ._native import AgentError as AgentError
from ._native import AgentResponse as AgentResponse
from ._native import BuilderError as BuilderError
from ._native import ConfigurationOrigin as ConfigurationOrigin
from ._native import ConnectionFailedError as ConnectionFailedError
from ._native import DebuggerResponse as DebuggerResponse
from ._native import DebuggerSender as DebuggerSender
from ._native import DebuggerSenderError as DebuggerSenderError
from ._native import DebuggerTrackType as DebuggerTrackType
from ._native import DeserializationError as DeserializationError
from ._native import HTTPClient as HTTPClient
from ._native import HttpClientError as HttpClientError
from ._native import HttpIoError as HttpIoError
from ._native import HttpResponse as HttpResponse
from ._native import InvalidConfigError as InvalidConfigError
from ._native import IoError as IoError
from ._native import LogLevel as LogLevel
from ._native import MetricContext as MetricContext
from ._native import MetricNamespace as MetricNamespace
from ._native import MetricType as MetricType
from ._native import NetworkError as NetworkError
from ._native import PyConfigurator as PyConfigurator
from ._native import PyTracerMetadata as PyTracerMetadata
from ._native import RemoteConfigCapabilities as RemoteConfigCapabilities
from ._native import RemoteConfigChange as RemoteConfigChange
from ._native import RemoteConfigClient as RemoteConfigClient
from ._native import RemoteConfigProduct as RemoteConfigProduct
from ._native import RemoteConfigReader as RemoteConfigReader
from ._native import RequestError as RequestError
from ._native import RequestFailedError as RequestFailedError
from ._native import SerializationError as SerializationError
from ._native import SharedRuntime as SharedRuntime
from ._native import SymDBSender as SymDBSender
from ._native import TelemetryWorker as TelemetryWorker
from ._native import TimedOutError as TimedOutError
from ._native import TraceBuffer as TraceBuffer
from ._native import TraceExporter as TraceExporter
from ._native import TraceExporterBuilder as TraceExporterBuilder
from ._native import config as config
from ._native import generate_128bit_trace_id as generate_128bit_trace_id
from ._native import list_distributions as list_distributions
from ._native import logger as logger
from ._native import process_metrics as process_metrics
from ._native import rand64bits as rand64bits
from ._native import read_distribution as read_distribution
from ._native import scan_distributions as scan_distributions
from ._native import seed as seed
from ._native import store_metadata as store_metadata
from ._native import total_memory_bytes as total_memory_bytes
from ._native import uuid4 as uuid4


try:
    from ._native import DDSketch as DDSketch
    from ._native import ffe as ffe
except ImportError:
    pass

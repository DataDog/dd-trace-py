from importlib import import_module
import sys


# Load the extension under its real name so it can find its siblings. Keep the
# old path as an alias for existing imports and pickles, not a second module.
_native = sys.modules[f"{__name__}._native"] = import_module("_ddtrace_native._native")

from ._native import REMOTE_CONFIG_AGENTLESS_SUPPORTED as REMOTE_CONFIG_AGENTLESS_SUPPORTED  # noqa: E402
from ._native import AgentError as AgentError  # noqa: E402
from ._native import AgentResponse as AgentResponse  # noqa: E402
from ._native import BuilderError as BuilderError  # noqa: E402
from ._native import ConfigurationOrigin as ConfigurationOrigin  # noqa: E402
from ._native import ConnectionFailedError as ConnectionFailedError  # noqa: E402
from ._native import DebuggerResponse as DebuggerResponse  # noqa: E402
from ._native import DebuggerSender as DebuggerSender  # noqa: E402
from ._native import DebuggerSenderError as DebuggerSenderError  # noqa: E402
from ._native import DebuggerTrackType as DebuggerTrackType  # noqa: E402
from ._native import DeserializationError as DeserializationError  # noqa: E402
from ._native import HTTPClient as HTTPClient  # noqa: E402
from ._native import HttpClientError as HttpClientError  # noqa: E402
from ._native import HttpIoError as HttpIoError  # noqa: E402
from ._native import HttpResponse as HttpResponse  # noqa: E402
from ._native import InvalidConfigError as InvalidConfigError  # noqa: E402
from ._native import IoError as IoError  # noqa: E402
from ._native import LogLevel as LogLevel  # noqa: E402
from ._native import MetricContext as MetricContext  # noqa: E402
from ._native import MetricNamespace as MetricNamespace  # noqa: E402
from ._native import MetricType as MetricType  # noqa: E402
from ._native import NetworkError as NetworkError  # noqa: E402
from ._native import PyConfigurator as PyConfigurator  # noqa: E402
from ._native import PyTracerMetadata as PyTracerMetadata  # noqa: E402
from ._native import RemoteConfigCapabilities as RemoteConfigCapabilities  # noqa: E402
from ._native import RemoteConfigChange as RemoteConfigChange  # noqa: E402
from ._native import RemoteConfigClient as RemoteConfigClient  # noqa: E402
from ._native import RemoteConfigProduct as RemoteConfigProduct  # noqa: E402
from ._native import RemoteConfigReader as RemoteConfigReader  # noqa: E402
from ._native import RequestError as RequestError  # noqa: E402
from ._native import RequestFailedError as RequestFailedError  # noqa: E402
from ._native import SerializationError as SerializationError  # noqa: E402
from ._native import SharedRuntime as SharedRuntime  # noqa: E402
from ._native import SymDBSender as SymDBSender  # noqa: E402
from ._native import TelemetryWorker as TelemetryWorker  # noqa: E402
from ._native import TimedOutError as TimedOutError  # noqa: E402
from ._native import TraceBuffer as TraceBuffer  # noqa: E402
from ._native import TraceBufferV1 as TraceBufferV1  # noqa: E402
from ._native import TraceExporter as TraceExporter  # noqa: E402
from ._native import TraceExporterBuilder as TraceExporterBuilder  # noqa: E402
from ._native import config as config  # noqa: E402
from ._native import generate_128bit_trace_id as generate_128bit_trace_id  # noqa: E402
from ._native import list_distributions as list_distributions  # noqa: E402
from ._native import logger as logger  # noqa: E402
from ._native import process_metrics as process_metrics  # noqa: E402
from ._native import rand64bits as rand64bits  # noqa: E402
from ._native import read_distribution as read_distribution  # noqa: E402
from ._native import run_command as run_command  # noqa: E402
from ._native import scan_distributions as scan_distributions  # noqa: E402
from ._native import seed as seed  # noqa: E402
from ._native import store_metadata as store_metadata  # noqa: E402
from ._native import total_memory_bytes as total_memory_bytes  # noqa: E402
from ._native import uuid4 as uuid4  # noqa: E402


try:
    from ._native import DDSketch as DDSketch
    from ._native import ffe as ffe
except ImportError:
    pass

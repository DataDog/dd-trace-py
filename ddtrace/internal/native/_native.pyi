import abc
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
import contextvars
from enum import Enum
import sys
from typing import Any
from typing import Callable
from typing import Literal
from typing import Optional
from typing import TypeVar
from typing import Union

from ddtrace._trace.span import Span
from ddtrace._trace.types import _AttributeValueType

# Mirror of ddtrace._trace.provider.ActiveTrace (a Span or a Context).
ActiveTrace = Union[Span, Context]

_SpanDataT = TypeVar("_SpanDataT", bound="SpanData")
_ContextT = TypeVar("_ContextT", bound="Context")

class DDSketch:
    def __init__(self): ...
    def add(self, value: float) -> None: ...
    def to_proto(self) -> bytes: ...
    @property
    def count(self) -> float: ...

class PyConfigurator:
    """
    PyConfigurator is a class responsible for configuring the Python environment
    for the application. It allows setting environment variables, command-line
    arguments, and file overrides, and retrieving the current configuration.
    """

    def __init__(self, debug_logs: bool):
        """
        Initialize the PyConfigurator.
        :param debug_logs: A boolean indicating whether debug logs should be enabled.
        """
        ...
    def set_local_file_override(self, file: str) -> None:
        """
        Overrides the local file path for the configuration. Should not be used outside of tests.
        :param file: The path to the local file to override.
        """
        ...
    def set_managed_file_override(self, file: str) -> None:
        """
        Overrides the managed file path for the configuration. Should not be used outside of tests.
        :param file: The path to the managed file to override.
        """
        ...
    def get_configuration(self) -> list[dict[str, str]]:
        """
        Retrieve the on-disk configuration.
        :return: A list of dictionaries containing the configuration:
            [{"source": ..., "key": ..., "value": ..., "config_id": ...}]
        """
        ...
    @property
    def local_stable_config_type(self) -> str:
        """
        Retrieve the local stable configuration type.
        :return: A string representing the local stable configuration type.
        """
        ...
    @property
    def fleet_stable_config_type(self) -> str:
        """
        Retrieve the fleet stable configuration type.
        :return: A string representing the fleet stable configuration type.
        """
        ...

class StacktraceCollection:
    Disabled: StacktraceCollection
    WithoutSymbols: StacktraceCollection
    EnabledWithInprocessSymbols: StacktraceCollection
    EnabledWithSymbolsInReceiver: StacktraceCollection

class CrashtrackerConfiguration:
    def __init__(
        self,
        additional_files: list[str],
        create_alt_stack: bool,
        use_alt_stack: bool,
        timeout_ms: int,
        resolve_frames: StacktraceCollection,
        collect_all_threads: bool,
        max_threads: int,
        endpoint: Optional[str] = None,
        unix_socket_path: Optional[str] = None,
        test_token: Optional[str] = None,
        api_key: Optional[str] = None,
        collect_otel_thread_contexts: bool = False,
    ): ...

class CrashtrackerReceiverConfig:
    def __init__(
        self,
        args: list[str],
        env: dict[str, str],
        path_to_receiver_binary: str,
        stderr_filename: Optional[str],
        stdout_filename: Optional[str],
    ): ...

class CrashtrackerMetadata:
    def __init__(self, library_name: str, library_version: str, family: str, tags: dict[str, str]): ...

class CrashtrackerStatus:
    NotInitialized: CrashtrackerStatus
    Initialized: CrashtrackerStatus
    FailedToInitialize: CrashtrackerStatus

def crashtracker_init(
    config: CrashtrackerConfiguration,
    receiver_config: CrashtrackerReceiverConfig,
    metadata: CrashtrackerMetadata,
) -> None: ...
def crashtracker_on_fork(
    config: CrashtrackerConfiguration, receiver_config: CrashtrackerReceiverConfig, metadata: CrashtrackerMetadata
) -> None: ...
def crashtracker_status() -> CrashtrackerStatus: ...
def crashtracker_receiver() -> None: ...
def crashtracker_report_unhandled_exception(
    exception_type: Optional[str],
    exception_message: Optional[str],
    frames: list[dict[str, Optional[str]]],
) -> None: ...

class PyTracerMetadata:
    """
    Stores the configuration settings for the Tracer.
    This data is saved in a temporary file while the Tracer is running.
    """

    def __init__(
        self,
        runtime_id: Optional[str],
        tracer_version: str,
        hostname: str,
        service_name: Optional[str],
        service_env: Optional[str],
        service_version: Optional[str],
        process_tags: Optional[str],
        container_id: Optional[str],
    ):
        """
        Initialize the `PyTracerMetadata`.
        :param runtime_id: Runtime UUID.
        :param tracer_version: Version of the tracer (e.g., "1.0.0").
        :param hostname: Identifier of the machine running the tracer.
        :param service_name: Name of the service being instrumented.
        :param service_env: Environment of the service being instrumented.
        :param service_version: Version of the service being instrumented.
        :param process_tags: Process tags of the application being instrumented.
        :param container_id: Container id seen by the application.
        """
        ...

class PyAnonymousFileHandle:
    """
    Represents an anonymous file handle.
    On Linux, it uses `memfd` (memory file descriptors) to create temporary files in memory.
    """

    def __init__(self): ...

def store_metadata(data: PyTracerMetadata) -> PyAnonymousFileHandle:
    """
    Create an anonymous file storing the tracer configuration.
    :param data: The tracer configuration to store.
    """
    ...

if sys.implementation.name == "cpython" and sys.version_info >= (3, 14):
    def register_context_watcher() -> bool:
        """Register the Python context watcher if a watcher slot is available."""
        ...
    def is_context_watcher_registered() -> bool:
        """Return whether the Python context watcher is registered."""
        ...

if sys.platform == "linux":
    def sync_otel_thread_context(ctx: Optional[Union[Context, SpanData]]) -> None:
        """Publish IDs and sampling flags from the active span or Context.

        Spans use their local root's sampling priority and span ID. A bare Context
        publishes zero for the local root span ID. None, unsupported values, invalid
        Context IDs, and sampling lookup failures detach the current thread context.
        Lookup failures also propagate to the caller.
        """
        ...

class SharedRuntime:
    """
    SharedRuntime manages a shared Tokio async runtime used by TraceExporter instances.
    It provides fork-safety hooks to pause and resume the runtime around process forks.
    """

    def __init__(self) -> None: ...
    def before_fork(self) -> None:
        """Prepare the shared runtime for forking. Call this before os.fork()."""
        ...
    def after_fork_parent(self) -> None:
        """Resume the shared runtime in the parent process after forking."""
        ...
    def restart_pending(self) -> bool:
        """Return whether the runtime was inherited through a fork and not rebuilt yet."""
        ...
    def after_fork_child(self) -> None:
        """Re-initialize the shared runtime in the child process after forking."""
        ...
    def defer_after_fork_child(self) -> None:
        """Prevent lazy runtime restart while Python child hooks run."""
        ...
    def before_python_fork(self) -> None:
        """Mark a Python-managed fork so native preparation does not pause workers."""
        ...
    def after_python_fork_parent(self) -> None:
        """Clear the Python-managed fork mark in the parent."""
        ...
    def allow_after_fork_child(self) -> None:
        """Allow lazy runtime restart after Python child hooks finish."""
        ...
    def register_at_fork(self) -> None:
        """Register native fork handlers for this shared runtime."""
        ...
    def shutdown(self, timeout_ms: Optional[int] = None) -> None:
        """Gracefully shut down the shared runtime.

        Args:
            timeout_ms: Maximum time in milliseconds to wait for shutdown.
                If None, waits indefinitely.
        """
        ...
    def shutdown_in_thread(self, timeout_ms: Optional[int] = None) -> None:
        """Gracefully shut down the shared runtime.
        The code is run in a separate thread to bypass a stale thread local storage.

        Args:
            timeout_ms: Maximum time in milliseconds to wait for shutdown.
                If None, waits indefinitely.
        """
        ...
    def debug(self) -> str:
        """Returns a string representation of the runtime. Should only be used for debugging."""
        ...

class TelemetryWorker:
    """Native instrumentation-telemetry worker.

    Wraps a ``Full``-flavor telemetry worker spawned on the shared
    :class:`SharedRuntime`. The worker runs on the
    shared runtime (no dedicated Python thread) and is reset on fork by the
    runtime's fork hooks, preserving root-only app-started/app-closing.

    All constructor parameters after ``runtime`` are keyword-only.
    """

    def __new__(
        cls,
        runtime: SharedRuntime,
        *,
        service: str,
        env: Optional[str],
        app_version: Optional[str],
        language_name: str,
        language_version: str,
        tracer_version: str,
        runtime_id: str,
        runtime_name: Optional[str],
        runtime_version: Optional[str],
        process_tags: Optional[str],
        hostname: str,
        os: Optional[str],
        os_version: Optional[str],
        architecture: Optional[str],
        kernel_name: Optional[str],
        kernel_release: Optional[str],
        kernel_version: Optional[str],
        container_id: Optional[str],
        endpoint_url: str,
        api_key: Optional[str],
        session_id: str,
        parent_session_id: Optional[str],
        root_session_id: Optional[str],
        heartbeat_interval_secs: float,
        extended_heartbeat_interval_secs: float,
        debug_enabled: bool,
        emit_app_lifecycle: bool = ...,
        endpoints_message_limit: int = ...,
        test_session_token: Optional[str] = ...,
        install_id: Optional[str] = ...,
        install_type: Optional[str] = ...,
        install_time: Optional[str] = ...,
    ) -> TelemetryWorker:
        """Build and spawn the worker on ``runtime``.

        :param endpoint_url: BASE url. Agent: e.g. ``"http://host:8126"`` (the
            ``/telemetry/proxy/api/v2/apmtelemetry`` path is appended). Agentless:
            the intake base url (the ``/api/v2/apmtelemetry`` path is appended).
        :param api_key: when not ``None`` selects agentless/direct submission
            (sets ``dd-api-key`` and the direct path); when ``None`` the worker
            POSTs through the agent proxy.
        :param emit_app_lifecycle: when ``False`` (forked children) ``start()``
            schedules heartbeats/flushes but emits neither ``app-started`` nor
            ``app-closing`` — only the root process emits them. Defaults to ``True``.
        :param endpoints_message_limit: most endpoints serialized into one
            ``app-endpoints`` payload; the rest stay queued for the following payloads,
            which are flagged ``is_first: false``. Defaults to unlimited.
        :raises ValueError: on an invalid endpoint or if the worker cannot be spawned.
        """
        ...
    def start(self) -> None:
        """Send the app-started lifecycle event. Call ONCE, on the origin process only."""
        ...
    def stop(self, send_app_closing: bool) -> None:
        """Flush and shut the worker down, waiting briefly for it to drain.

        Emits app-closing (origin process only) and flushes remaining batches
        during teardown.

        WARNING: send_app_closing is currently ineffective and ignored. Since
        the migration to libdatadog's telemetry worker, stop() always emits
        app-closing in the origin process during teardown. If stopping
        without app-closing is needed again, the behavior must be fixed in
        libdatadog first (TODO).
        """
        ...
    def flush(self) -> None:
        """Force a data flush. Does not emit any lifecycle event. Non-blocking."""
        ...
    def add_configuration(
        self, name: str, value: Optional[str], origin: ConfigurationOrigin, config_id: Optional[str], seq_id: int
    ) -> None:
        """Queue a configuration change.

        :param origin: a :class:`ConfigurationOrigin` (e.g. ``ConfigurationOrigin.env_var``).
        """
        ...
    def add_integration(
        self,
        name: str,
        version: Optional[str],
        enabled: bool,
        compatible: Optional[bool],
        auto_enabled: Optional[bool],
        error: Optional[str] = None,
    ) -> None:
        """Track a patch/integration outcome (app-integrations-change).

        :param error: failure detail when patching failed (None when it succeeded).
        """
        ...
    def add_dependency(
        self,
        name: str,
        version: Optional[str],
        metadata: Optional[list[tuple[str, str]]],
    ) -> None:
        """Report a loaded dependency (app-dependencies-loaded / app-started).

        :param metadata: optional SCA metadata as ``(type, value)`` pairs, where ``value``
            is an opaque stringified-JSON payload (per the ``dependency_metadata`` telemetry
            schema), passed through verbatim. Pass ``None`` to omit the field (SCA disabled),
            or ``[]`` to emit an empty array (SCA enabled, no findings).
        """
        ...
    def add_log(
        self, identifier: int, message: str, level: LogLevel, stack_trace: Optional[str], tags: Optional[str]
    ) -> None:
        """Queue a (pre-formatted, pre-deduped) log.

        :param identifier: the Python-computed dedup key (passed through as-is).
        :param level: a :class:`LogLevel` (``LogLevel.ERROR``/``WARN``/``DEBUG``).
        :param tags: a pre-formatted tag string (e.g. ``"k:v,k2:v2"``) or ``None``.
        """
        ...
    def register_metric_context(
        self,
        namespace: MetricNamespace,
        name: str,
        metric_type: MetricType,
        tags: list[str],
        common: bool,
    ) -> MetricContext:
        """Register a metric context and return an opaque handle for :meth:`add_point`.

        Call ONCE per unique ``(namespace, name, type, tags)`` — the caller caches the
        returned handle; registering the same metric twice creates a duplicate context.
        The handle is only valid for this worker instance.

        :param namespace: a :class:`MetricNamespace`.
        :param metric_type: a :class:`MetricType`. ``MetricType.rate`` aggregates
            as a count sum; the backend divides by the flush interval.
        :param tags: a list of ``"key:value"`` strings.
        """
        ...
    def add_point(self, context: MetricContext, value: float) -> None:
        """Add ``value`` to a context returned by :meth:`register_metric_context`.

        For contexts registered *with* tags. Use :meth:`add_point_with_tags` for untagged
        contexts whose tags vary per point.
        """
        ...
    def add_point_with_tags(self, context: MetricContext, value: float, tags: list[str]) -> None:
        """Add ``value`` to an untagged context with ``tags`` (``"k:v"`` strings) on the point."""
        ...
    def add_product_change(self, product: str, enabled: bool, version: Optional[str]) -> None:
        """Record a product enable/disable change (app-product-change).

        :param product: e.g. ``mlobs``, ``dynamic_instrumentation``,
            ``profiler``, ``appsec`` (any string is accepted as the product name).
        """
        ...
    def add_endpoint(
        self,
        method: str,
        path: str,
        operation_name: Optional[str],
        resource_name: Optional[str],
        request_body_type: Optional[list[str]] = None,
        response_body_type: Optional[list[str]] = None,
        response_code: Optional[list[int]] = None,
    ) -> None:
        """Report an instrumented endpoint (ASM app-endpoints).

        :param method: HTTP method (unknown methods map to ``"*"``; empty => unset).
        :param path: request path; empty => unset.
        :param request_body_type: declared request media types (API Security inventory).
        :param response_body_type: declared response media types (API Security inventory).
        :param response_code: declared response status codes (API Security inventory).
        """
        ...

class DebuggerTrackType:
    """Which debugger track a payload belongs to. (decides the endpoint)"""

    Diagnostics: DebuggerTrackType
    Snapshots: DebuggerTrackType
    Logs: DebuggerTrackType
    def __int__(self) -> int: ...
    def __str__(self) -> str: ...
    def __eq__(self, other: object) -> bool: ...
    def __hash__(self) -> int: ...
    def __repr__(self) -> str: ...

class DebuggerResponse:
    """A response from the debugger payload receiver"""

    @property
    def accepted(self) -> bool:
        """Whether the intake took the payload."""
        ...
    @property
    def status(self) -> Optional[int]:
        """The response status, or ``None`` when the payload was accepted."""
        ...
    @property
    def body(self) -> str:
        """The response body. Empty unless the payload was rejected."""
        ...
    def __repr__(self) -> str: ...

class DebuggerSenderError(Exception):
    """A payload could not be delivered to the debugger intake (transport failure or timeout)."""

class DebuggerSender:
    """Sender for debugger-related payloads.

    Wraps the ``datadog-live-debugger`` sender.

    All constructor parameters after ``runtime`` are keyword-only.
    """

    def __new__(
        cls,
        runtime: SharedRuntime,
        *,
        url: Optional[str] = ...,
        site: Optional[str] = ...,
        api_key: Optional[str] = ...,
        tags: str = ...,
        timeout_ms: int = ...,
        test_session_token: Optional[str] = ...,
    ) -> DebuggerSender:
        """Build a sender on ``runtime``.

        :param url: the trace agent URL (``http``, ``https`` or
            ``unix:///path.sock``) for agent-proxied uploads. Combined with
            ``api_key`` it becomes a direct intake URL, which is how tests point
            agentless mode at a local intake.
        :param site: e.g. ``"datadoghq.com"``; with ``api_key`` and no ``url``
            the endpoint becomes ``https://debugger-intake.{site}``.
        :param api_key: when not ``None`` selects agentless/direct submission
            (sets ``dd-api-key`` and the direct path).
        :param tags: unencoded ``"key:value,key:value"``, percent-encoded here
            for the ``ddtags`` query string.
        :raises ValueError: if neither ``url`` nor ``site`` + ``api_key`` is
            given, or the resulting endpoint is invalid.
        """
        ...
    @property
    def agentless(self) -> bool:
        """Whether payloads go straight to the intake rather than via the agent."""
        ...
    def downgrade_to_diagnostics(self) -> bool:
        """Point the logs and snapshots tracks at the diagnostics endpoint.

        For agents that do not proxy ``/debugger/v2/input``. A no-op in agentless
        mode, where all three tracks already share one intake path. Returns
        whether anything changed.
        """
        ...
    def reset_endpoints(self) -> None:
        """Undo a downgrade, restoring the endpoints derived at construction."""
        ...
    def send(self, payload: bytes, debugger_type: DebuggerTrackType) -> DebuggerResponse:
        """POST a JSON array of payloads (``[{...},{...}]``), blocking on the response.

        :raises DebuggerSenderError: if the request never completed (transport
            failure or timeout).
        """
        ...

class SymDBSender:
    """Sender for symbol database (SymDB) uploads.

    Reaches Datadog through the same intake host as :class:`DebuggerSender`, but
    shares nothing else: the body is forwarded verbatim, the tags travel in
    ``X-Datadog-Additional-Tags`` rather than a ``ddtags`` query string, and there
    is no track negotiation or downgrade.

    All constructor parameters after ``runtime`` are keyword-only.
    """

    def __new__(
        cls,
        runtime: SharedRuntime,
        *,
        url: Optional[str] = ...,
        site: Optional[str] = ...,
        api_key: Optional[str] = ...,
        tags: str = ...,
        timeout_ms: int = ...,
        test_session_token: Optional[str] = ...,
    ) -> SymDBSender:
        """Build a sender on ``runtime``.

        ``url`` / ``site`` / ``api_key`` select the agent or the intake exactly as
        for :class:`DebuggerSender`. ``tags`` is sent verbatim in the
        ``X-Datadog-Additional-Tags`` header.

        :raises ValueError: if neither ``url`` nor ``site`` + ``api_key`` is
            given, or the resulting endpoint is invalid.
        """
        ...
    @property
    def agentless(self) -> bool:
        """Whether payloads go straight to the intake rather than via the agent."""
        ...
    def send(self, payload: bytes, content_type: str) -> DebuggerResponse:
        """POST a SymDB payload verbatim, blocking on the response.

        :param content_type: the caller's multipart content type.
        :raises DebuggerSenderError: if the request never completed (transport
            failure or timeout).
        """
        ...

class TraceExporter:
    """
    TraceExporter is a class responsible for exporting traces to the Agent.
    """

    def set_telemetry_handle(self, worker: Optional[TelemetryWorker] = None) -> None:
        """
        Report the exporter's ``trace_api.*`` health metrics through an existing
        instrumentation-telemetry worker instead of a dedicated one.
        """
        ...

    def __init__(self):
        """
        Initialize a TraceExporter.
        """
        ...
    def send(self, data: bytes) -> str:
        """
        Send a trace payload to the Agent.
        :param data: The msgpack encoded trace payload to send.
        """
        ...
    def set_otlp_resource_attributes(self, attributes: dict[str, str]) -> None:
        """Replace the resource attributes used by subsequent OTLP trace exports."""
        ...
    def shutdown(self, timeout_ns: int) -> None:
        """
        Shutdown the TraceExporter, releasing any resources and ensuring all pending stats are sent.
        This method should be called before the application exits to ensure proper cleanup.
        :param timeout_ns: The maximum time to wait for shutdown in nanoseconds.
        """
        ...
    def drop(self) -> None:
        """
        Drop the TraceExporter, releasing any resources without sending pending stats.
        """
        ...
    def debug(self) -> str:
        """
        Returns a string representation of the exporter.
        Should only be used for debugging.
        """
        ...

class TraceExporterBuilder:
    """
    TraceExporterBuilder is a class responsible for building a TraceExporter.
    """

    def __init__(self):
        """
        Initialize a TraceExporterBuilder.
        """
        ...
    def set_hostname(self, hostname: str) -> TraceExporterBuilder:
        """
        Set the hostname of the TraceExporter.
        :param hostname: The hostname to set for the TraceExporter.
        """
        ...
    def set_url(self, url: str) -> TraceExporterBuilder:
        """
        Set the agent url of the TraceExporter.
        :param url: The URL of the agent to send traces to.
        """
        ...
    def set_dogstatsd_url(self, url: str) -> TraceExporterBuilder:
        """
        Set the DogStatsD URL of the TraceExporter.
        :param url: The URL of the DogStatsD endpoint.
        """
        ...
    def set_env(self, env: str) -> TraceExporterBuilder:
        """
        Set the env of the TraceExporter.
        :param env: The environment name (e.g., 'prod', 'staging', 'dev').
        """
        ...
    def set_app_version(self, version: str) -> TraceExporterBuilder:
        """
        Set the app version of the TraceExporter.
        :param version: The version string of the application.
        """
        ...
    def set_service(self, service: str) -> TraceExporterBuilder:
        """
        Set the service name of the TraceExporter.
        :param version: The version string of the application.
        """
        ...
    def set_git_commit_sha(self, git_commit_sha: str) -> TraceExporterBuilder:
        """
        Set the git commit sha of the TraceExporter.
        :param git_commit_sha: The git commit SHA of the current code version.
        """
        ...
    def set_runtime_id(self, runtime_id: str) -> TraceExporterBuilder:
        """
        Set the runtime id of the TraceExporter.
        :param runtime_id: The runtime UUID of the current process. A fresh UUID is generated
            if unset.
        """
        ...
    def set_process_tags(self, process_tags: str) -> TraceExporterBuilder:
        """
        Set the process tags to be included in the stats payload.
        :param process_tags: Comma-separated list of key:value process tags (e.g., "key1:val1,key2:val2").
        """
        ...
    def set_tracer_tags(self, tracer_tags: list[str]) -> TraceExporterBuilder:
        """Set tracer tags on the OTLP metrics resource."""
        ...
    def set_tracer_version(self, version: str) -> TraceExporterBuilder:
        """
        Set the tracer version of the TraceExporter.
        :param version: The version string of the tracer.
        """
        ...
    def set_language(self, language: str) -> TraceExporterBuilder:
        """
        Set the language of the TraceExporter.
        :param language: The programming language being traced (e.g., 'python').
        """
        ...
    def set_language_version(self, version: str) -> TraceExporterBuilder:
        """
        Set the language version of the TraceExporter.
        :param version: The version string of the programming language.
        """
        ...
    def set_language_interpreter(self, interpreter: str) -> TraceExporterBuilder:
        """
        Set the language interpreter of the TraceExporter.
        :param vendor: The language interpreter.
        """
        ...
    def set_language_interpreter_vendor(self, vendor: str) -> TraceExporterBuilder:
        """
        Set the language interpreter vendor of the TraceExporter.
        :param vendor: The vendor of the language interpreter.
        """
        ...
    def set_test_session_token(self, token: str) -> TraceExporterBuilder:
        """
        Set the test session token for the TraceExporter.
        :param token: The test session token to use for authentication.
        """
        ...
    def set_input_format(self, input_format: str) -> TraceExporterBuilder:
        """
        Set the input format for the trace data.
        :param input_format: The format to use for input traces (supported values are "v0.4" and "v0.5").
        :raises ValueError: If input_format is not a supported value.
        """
        ...
    def set_output_format(self, output_format: str) -> TraceExporterBuilder:
        """
        Set the output format for the trace data.
        :param output_format: The format to use for output traces (supported values are "v0.4" and "v0.5").
        :raises ValueError: If output_format is not a supported value.
        """
        ...
    def set_client_computed_top_level(self) -> TraceExporterBuilder:
        """
        Set the header indicating the tracer has computed the top-level tag
        """
        ...
    def set_client_computed_stats(self) -> TraceExporterBuilder:
        """
        Set the header indicating the tracer has already computed stats.
        This should not be used along with `enable_stats`.
        The main use is to opt-out trace metrics.
        """
        ...
    def enable_stats(self, bucket_size_ns: int) -> TraceExporterBuilder:
        """
        Enable stats computation in the TraceExporter
        :param bucket_size_ns: The size of stats bucket in nanoseconds.
        """

    def set_additional_metric_tag_keys(self, tag_keys: list[str]) -> TraceExporterBuilder:
        """Set span tag keys included in computed stats."""
        ...

    def set_stats_cardinality_limit(
        self,
        whole_key_limit: int,
        resource_limit: int,
        http_endpoint_limit: int,
        peer_tags_limit: int,
        additional_tags_limit: int,
    ) -> TraceExporterBuilder:
        """
        Override the cardinality limits used by stats computation. Aggregation keys beyond a limit
        are collapsed into a sentinel value. Requires stats computation to be enabled via
        enable_stats.
        :param whole_key_limit: Maximum number of distinct aggregation keys per time bucket.
        :param resource_limit: Maximum number of distinct resource names.
        :param http_endpoint_limit: Maximum number of distinct HTTP endpoints.
        :param peer_tags_limit: Maximum number of distinct peer tag combinations.
        :param additional_tags_limit: Maximum number of distinct additional tag combinations.
        """
        ...

    def enable_client_side_stats_obfuscation(self) -> TraceExporterBuilder:
        """
        Obfuscate client side stats buckets in the client instead of in the agent.
        """
        ...
    def enable_telemetry(
        self,
        heartbeat_ms: int,
        debug_enabled: bool,
    ) -> TraceExporterBuilder:
        """
        Emit telemetry in the TraceExporter
        :param heartbeat: The flush interval for telemetry metrics in milliseconds.
        :param debug_enabled: Whether to enable debug logging for telemetry.
        """
        ...
    def enable_health_metrics(self) -> TraceExporterBuilder:
        """
        Enable health metrics in the TraceExporter
        """
        ...
    def set_agentless_endpoint(self, url: str, api_key: str) -> TraceExporterBuilder:
        """
        Send spans straight to the Datadog trace intake instead of to an agent.

        Payloads are always JSON in this mode, so the output format is ignored. Mutually
        exclusive with :meth:`set_url` and :meth:`set_otlp_endpoint`; ``build`` rejects the
        combination.
        :param url: Full intake URL including the path
            (e.g. "https://public-trace-http-intake.logs.datadoghq.com/v1/input").
        :param api_key: API key sent as the ``dd-api-key`` header.
        """
        ...
    def set_agentless_timeout(self, timeout_ms: int) -> TraceExporterBuilder:
        """
        Request timeout for the agentless intake transport (default 15s).

        Requires :meth:`set_agentless_endpoint`; ``build`` rejects it otherwise.
        """
        ...
    def set_agentless_stats_endpoint(self, url: str) -> TraceExporterBuilder:
        """
        Send client-computed trace stats to the Datadog stats intake instead of the agent.

        Requires :meth:`set_agentless_endpoint` (whose API key and timeout it reuses) and
        :meth:`enable_stats`. Mutually exclusive with :meth:`set_otlp_metrics_endpoint`;
        ``build`` rejects the combination.
        :param url: Full stats intake URL including the path
            (e.g. "https://trace.agent.datadoghq.com/api/v0.2/stats").
        """
        ...
    def set_otlp_endpoint(self, url: str) -> TraceExporterBuilder:
        """
        Set the OTLP endpoint for trace export.
        When set, traces are sent to this endpoint instead of the Datadog agent.
        The host language is responsible for resolving the endpoint from its own
        configuration (e.g. OTEL_EXPORTER_OTLP_TRACES_ENDPOINT).
        :param url: The full URL of the OTLP endpoint.
        """
        ...
    def set_otlp_protocol(self, protocol: str) -> TraceExporterBuilder:
        """
        Select the OTLP export protocol: "grpc", "http/json", or "http/protobuf".
        Any other value raises ValueError. gRPC supports plaintext endpoints only.
        :param protocol: The OTLP protocol.
        """
        ...
    def set_otlp_headers(self, headers: list[tuple[str, str]]) -> TraceExporterBuilder:
        """
        Set additional metadata for OTLP trace export requests.
        :param headers: A list of (key, value) header pairs. gRPC metadata keys must be lowercase.
        """
        ...
    def set_otlp_metrics_endpoint(self, url: str) -> TraceExporterBuilder:
        """
        Set the OTLP HTTP/JSON endpoint for trace-metrics export.
        When set, client-computed span stats are exported as the traces.span.sdk.metrics.duration
        OTLP histogram to this endpoint instead of the Datadog agent /v0.6/stats endpoint.
        Requires stats computation to be enabled via enable_stats.
        :param url: The full URL of the OTLP metrics endpoint (e.g. "http://localhost:4318/v1/metrics").
        """
        ...
    def set_otlp_metrics_headers(self, headers: list[tuple[str, str]]) -> TraceExporterBuilder:
        """
        Set additional HTTP headers for OTLP trace-metrics export requests.
        :param headers: A list of (key, value) header pairs.
        """
        ...
    def enable_otel_trace_semantics(self) -> TraceExporterBuilder:
        """
        Enable OTel trace semantics, which does not add DD-specific per-span attributes
        (e.g. operation.name, resource.name, span.type) to the OTLP payload. Driven by the
        DD_TRACE_OTEL_SEMANTICS_ENABLED environment variable.
        """
        ...
    def set_connection_timeout(self, timeout_ms: int) -> TraceExporterBuilder:
        """
        Set the connection timeout in milliseconds for trace export requests.
        :param timeout_ms: Timeout in milliseconds.
        """
        ...
    def set_restart_after_fork(self, restart_after_fork: bool) -> TraceExporterBuilder:
        """
        Configure whether the exporter's workers restart in a fork child.
        :param restart_after_fork: Whether inherited workers restart in the child.
        """
        ...
    def build(self, shared_runtime: SharedRuntime) -> TraceExporter:
        """
        Build and return a TraceExporter instance with the configured settings.
        This method consumes the builder, so it cannot be used again after calling build.
        :param shared_runtime: A SharedRuntime instance to share with this exporter.
        :return: A configured TraceExporter instance.
        :raises ValueError: If the builder has already been consumed or if required settings are missing.
        """
        ...
    def debug(self) -> str:
        """
        Returns a string representation of the exporter.
        Should only be used for debugging.
        """
        ...

class TraceBuffer:
    """Buffer finished trace chunks and export them from a libdatadog worker."""

    def __init__(
        self,
        builder: TraceExporterBuilder,
        shared_runtime: SharedRuntime,
        max_buffered_bytes: Optional[int] = None,
        flush_threshold_bytes: Optional[int] = None,
        max_flush_interval_ns: Optional[int] = None,
        synchronous_export: bool = False,
        synchronous_export_timeout_ns: Optional[int] = None,
    ) -> None:
        """Consume builder and start the export worker. None keeps the libdatadog default."""
        ...
    def write(self, spans: Iterable[SpanData], dd_origin: Optional[str] = None) -> Optional[str]:
        """Add one trace chunk. Return None if the buffer took every span, or else the reason.

        This method never raises, because Span.finish() calls it inside application code.
        """
        ...
    def force_flush(self) -> None:
        """Tell the worker to export the buffered chunks, and do not wait."""
        ...
    def flush(self, timeout_ns: int) -> None:
        """Export the buffered chunks and wait up to timeout_ns. A timeout_ns of 0 does not wait."""
        ...
    def shutdown(self, timeout_ns: int) -> None:
        """Export the buffered chunks, then stop the worker and the exporter within about timeout_ns.

        Call this method before you discard the buffer. If you do not, the exporter workers run
        until the runtime shuts down. The exporter shutdown gets 20% of timeout_ns, between 0.5 and
        2 seconds and never more than timeout_ns.
        """
        ...
    def discard(self, timeout_ns: int) -> None:
        """Stop the worker within about timeout_ns and drop the queued chunks without exporting them.

        Unlike shutdown, this neither flushes the buffer nor sends the final client-side stats. The
        exporter workers stay registered on the runtime until it shuts down.
        """
        ...
    def set_otlp_resource_attributes(self, attributes: dict[str, str]) -> None:
        """Replace the custom resource attributes of subsequent OTLP trace exports.

        Does nothing after shutdown or discard.
        """
        ...
    def set_telemetry_handle(self, worker: Optional[TelemetryWorker] = None) -> None:
        """Send the exporter health metrics through worker. None stops the metrics."""
        ...
    def take_agent_response(self) -> Optional[str]:
        """Return and clear the body of the most recent changed agent response."""
        ...

class AgentResponse:
    """Sampling-rate response from the Datadog agent after a successful trace export."""

    rate_by_service: Mapping[str, float]

    def __init__(self, rate_by_service: Mapping[str, float]) -> None: ...

class AgentError(Exception):
    """
    Raised when there is an error in agent response processing.
    """

    ...

class BuilderError(Exception):
    """
    Raised when there is an error in the TraceExporterBuilder configuration.
    """

    ...

class SharedRuntimeError(Exception):
    """
    Raised when there is an error in the SharedRuntime lifecycle (fork hooks, shutdown, etc.).
    """

    ...

class logger:
    """
    Native logging module for configuring and managing log output.
    """

    @staticmethod
    def configure(
        output: Literal["stdout", "stderr", "file"] = "stdout",
        path: Optional[str] = None,
        max_files: Optional[int] = None,
        max_size_bytes: Optional[int] = None,
    ) -> None:
        """
        Configure the logger with the specified output destination.

        :param output: Output destination ("stdout", "stderr", or "file")
        :param path: File path (required if output is "file")
        :param max_files: Maximum number of log files to keep (for file output)
        :param max_size_bytes: Maximum size of each log file in bytes (for file output)
        :raises ValueError: If configuration is invalid
        """
        ...
    @staticmethod
    def disable(output: str) -> None:
        """
        Disable logging output by type.

        :param output: Output type to disable ("file", "stdout", or "stderr")
        :raises ValueError: If output type is invalid
        """
        ...
    @staticmethod
    def set_log_level(level: str) -> None:
        """
        Set the log level for the logger.

        :param level: Log level ("trace", "debug", "info", "warning", or "error")
        :raises ValueError: If log level is invalid
        """
        ...
    @staticmethod
    def log(level: str, message: str) -> None:
        """
        Logs messages

        :param level: Log level ("trace", "debug", "info", "warn", or "error")
        :param message: message to be displayed in the log.
        :raises ValueError: If log level is invalid
        """
        ...

class DeserializationError(Exception):
    """
    Raised when there is an error deserializing trace payload.
    """

    ...

class IoError(Exception):
    """
    Raised when there is an I/O error during trace processing.
    """

    ...

class NetworkError(Exception):
    """
    Raised when there is a network-related error during trace processing.
    """

    ...

class RequestError(Exception):
    """
    Raised when the agent responds with an error code.
    """

    ...

class SerializationError(Exception):
    """
    Raised when there is an error serializing trace payload.
    """

    ...

class ffe:
    """Native Feature Flags and Experimentation module."""

    @staticmethod
    def get_evaluator_capabilities() -> list[str]: ...

    class FlagType(Enum):
        String = ...
        Integer = ...
        Float = ...
        Boolean = ...
        Object = ...

    class Reason(Enum):
        Static = ...
        Default = ...
        TargetingMatch = ...
        Split = ...
        Cached = ...
        Disabled = ...
        Unknown = ...
        Stale = ...
        Error = ...

    class ErrorCode(Enum):
        TypeMismatch = ...
        ParseError = ...
        FlagNotFound = ...
        TargetingKeyMissing = ...
        InvalidContext = ...
        ProviderNotReady = ...
        General = ...

    class DependencyEvaluation:
        @property
        def flag_key(self) -> str: ...
        @property
        def variant(self) -> Optional[str]: ...
        @property
        def allocation_key(self) -> Optional[str]: ...
        @property
        def serial_id(self) -> Optional[int]: ...
        @property
        def error_code(self) -> Optional[ffe.ErrorCode]: ...
        @property
        def reason(self) -> Optional[ffe.Reason]: ...
        @property
        def do_log(self) -> bool: ...
        @property
        def exposure_eligible(self) -> bool: ...
        @property
        def features(self) -> Optional[tuple[tuple[str, Union[str, float, bool], tuple[str, ...]], ...]]: ...

    class ResolutionDetails:
        @property
        def value(self) -> Optional[Any]: ...
        @property
        def error_code(self) -> Optional[ffe.ErrorCode]: ...
        @property
        def error_message(self) -> Optional[str]: ...
        @property
        def reason(self) -> Optional[ffe.Reason]: ...
        @property
        def variant(self) -> Optional[str]: ...
        @property
        def allocation_key(self) -> Optional[str]: ...
        @property
        def flag_metadata(self) -> dict[str, str]: ...
        @property
        def do_log(self) -> bool: ...
        @property
        def serial_id(self) -> Optional[int]: ...
        @property
        def dependency_evaluations(self) -> list[ffe.DependencyEvaluation]: ...
        @property
        def features(self) -> Optional[tuple[tuple[str, Union[str, float, bool], tuple[str, ...]], ...]]: ...

    class Configuration:
        def __init__(self, config_bytes: bytes) -> None: ...
        def resolve_value(self, flag_key: str, expected_type: ffe.FlagType, context: dict) -> ffe.ResolutionDetails: ...

class native_flare:
    class ListeningError(Exception): ...
    class LockError(Exception): ...
    class ParsingError(Exception): ...
    class SendError(Exception): ...
    class ZipError(Exception): ...

    class FlareAction:
        def __repr__(self) -> str: ...
        def is_send(self) -> bool: ...
        def is_set(self) -> bool: ...
        def is_unset(self) -> bool: ...
        @property
        def level(self) -> Optional[str]: ...
        @property
        def case_id(self) -> Optional[str]: ...
        @staticmethod
        def none_action() -> native_flare.FlareAction: ...

    class TracerFlareManager:
        def __init__(self, agent_url: str) -> None: ...
        def handle_remote_config_data(self, data: Any, product: str) -> native_flare.FlareAction: ...
        def zip_and_send(self, directory: str, send_action: native_flare.FlareAction) -> None: ...
        def set_current_log_level(self, level: str) -> None: ...

class Context:
    trace_id: Optional[int]
    span_id: Optional[int]
    _meta: dict[str, str]
    _metrics: dict[str, Any]
    _baggage: dict[str, Any]
    _span_links: list[Any]
    _is_remote: bool
    _reactivate: bool
    _otel_sampling_state_data: Optional[float]
    _otel_sampling_state_owner: Optional[Context]
    sampling_priority: Optional[Any]
    dd_origin: Optional[str]
    dd_user_id: Optional[str]
    _trace_id_64bits: Optional[int]
    _trace_flags: int
    _traceflags: str
    _traceparent: str
    _tracestate: str

    def __new__(
        cls: type[_ContextT],
        trace_id: Optional[int] = None,
        span_id: Optional[int] = None,
        dd_origin: Optional[str] = None,
        sampling_priority: Optional[float] = None,
        meta: Optional[dict[str, str]] = None,
        metrics: Optional[dict[str, Any]] = None,
        span_links: Optional[list[Any]] = None,
        baggage: Optional[dict[str, Any]] = None,
        is_remote: bool = True,
    ) -> _ContextT: ...
    def __enter__(self: _ContextT) -> _ContextT: ...
    def __exit__(self, *args: Any) -> None: ...
    def __getstate__(self) -> tuple: ...
    def __setstate__(self, state: tuple) -> None: ...
    def set_baggage_item(self, key: str, value: Any) -> None: ...
    def get_baggage_item(self, key: str) -> Optional[Any]: ...
    def get_all_baggage_items(self) -> dict[str, Any]: ...
    def remove_baggage_item(self, key: str) -> None: ...
    def remove_all_baggage_items(self) -> None: ...
    def copy(self: _ContextT, trace_id: int, span_id: int) -> _ContextT: ...
    def _with_baggage_item(self: _ContextT, key: str, value: Any) -> _ContextT: ...
    def _tracestate_entries(self, parent_id: Optional[int] = None) -> list[tuple[str, str]]: ...
    def _publish_sampling_decision(
        self, sampling_priority: Optional[Any], sample_rate: float, probabilistic_decision: bool
    ) -> None: ...
    @staticmethod
    def _register_tracestate_helpers(
        w3c_get_dd_list_member: Callable[..., str],
        w3c_build_tracestate_members: Callable[..., list[str]],
        normalize_otel_tracestate: Callable[[dict[str, str]], None],
        materialize_otel_sampling_decision: Callable[[dict[str, str], Optional[int], bool, float, bool], None],
        tracestate_max_bytes: int,
    ) -> None: ...

class SpanData:
    @staticmethod
    def _resolve_active_context(
        current: Optional[Union[SpanData, Context]], span_type: Optional[str] = None
    ) -> Optional[Union[SpanData, Context]]: ...

    name: str
    service: Optional[str]
    resource: str
    span_type: Optional[str]
    start_ns: int
    duration_ns: Optional[int]  # None when not set (duration == -1 sentinel)
    error: int
    span_id: int
    trace_id: int
    _trace_id_64bits: int
    start: float  # Convenience property: start_ns / 1e9 (in seconds)
    duration: Optional[float]  # Convenience property: duration_ns / 1e9 (in seconds)
    parent_id: Optional[int]  # TODO[5.0.0] change type to `int`
    _span_api: str
    _parent: Optional[Any]  # parent Span, or None for a root span
    _parent_context: Optional[Context]  # parent Context, or None
    context: Context  # this span's trace context, built lazily on first read

    def __new__(
        cls: type[_SpanDataT],
        name: str,
        service: Optional[str] = None,
        resource: Optional[str] = None,
        span_type: Optional[str] = None,
        trace_id: Optional[int] = None,
        span_id: Optional[int] = None,
        parent_id: Optional[int] = None,
        start: Optional[float] = None,
        context: Optional[Context] = None,  # parent Context, or None for a root span
        on_finish: Optional[Any] = None,  # placeholder for Span.__init__
        span_api: Optional[str] = None,
        links: Optional[list[SpanLink]] = None,  # placeholder for Span.__init__
    ) -> _SpanDataT: ...
    def _context_for_child(self) -> Context: ...
    def _set_sampling_decision_maker(self, sampling_mechanism: int) -> str: ...
    def _override_sampling_decision(
        self, decision: Optional[Union[int, float]], sampling_mechanism: int = 4
    ) -> None: ...
    @property
    def finished(self) -> bool: ...  # Read-only, returns duration_ns != -1
    @property
    def _is_top_level(self) -> bool: ...  # Read-only: no parent, or service differs from parent's
    @property
    def _local_root(self: _SpanDataT) -> _SpanDataT: ...
    @_local_root.setter
    def _local_root(self, value: SpanData) -> None: ...
    @_local_root.deleter
    def _local_root(self) -> None: ...
    @property
    def _service_entry_span(self: _SpanDataT) -> _SpanDataT: ...
    @_service_entry_span.setter
    def _service_entry_span(self, value: SpanData) -> None: ...
    @_service_entry_span.deleter
    def _service_entry_span(self) -> None: ...
    # Transitional: the native span does not implement these five methods. ddtrace._trace.span.Span
    # does, over its live dicts, and every span the tracer creates is a Span. They are declared here
    # because AppSec, IAST and security type their spans as SpanData; calling them on a bare SpanData
    # raises AttributeError. Remove them once callers encode their values and use the methods below.
    def _set_struct_tag(self, key: str, value: dict[str, Any]) -> None: ...
    def _get_struct_tag(self, key: str) -> Optional[dict[str, Any]]: ...
    def _remove_struct_tag(self, key: str) -> Optional[dict[str, Any]]: ...
    def _has_struct_tags(self) -> bool: ...
    def _get_struct_tags(self) -> dict[str, dict[str, Any]]: ...
    # The native span stores meta_struct as bytes: each product encodes its own value.
    def _encode_struct_tags(self) -> None: ...
    def _packed_struct_tags(self) -> dict[str, bytes]: ...
    def _set_meta_struct(self, key: str, value: bytes) -> None: ...
    def _get_meta_struct(self, key: str) -> Optional[bytes]: ...
    def _remove_meta_struct(self, key: str) -> Optional[bytes]: ...
    def _has_meta_structs(self) -> bool: ...
    def _get_meta_structs(self) -> dict[str, bytes]: ...
    def _set_ctx_item(self, key: str, val: Any) -> None: ...
    def _get_ctx_item(self, key: str) -> Optional[Any]: ...
    def _inherit_from_parent(self, parent: SpanData) -> None: ...
    def _set_link(
        self,
        trace_id: int,
        span_id: int,
        tracestate: Optional[str] = None,
        flags: Optional[int] = None,
        attributes: Optional[Mapping[str, _AttributeValueType]] = None,
    ) -> None: ...
    def _add_event(
        self,
        name: str,
        attributes: Optional[Mapping[str, _AttributeValueType]] = None,
        time_unix_nano: Optional[int] = None,
    ) -> None: ...
    def _get_links(self) -> list[SpanLink]: ...
    def _get_events(self) -> list[SpanEvent]: ...
    def _has_links(self) -> bool: ...
    def _has_events(self) -> bool: ...

    # Attribute API
    def _set_attribute(self, key: str, value: Union[str, int, float]) -> None: ...
    def _set_attributes(self, attrs: dict[str, Union[str, int, float]]) -> None: ...
    def _has_attribute(self, key: str) -> bool: ...
    def _remove_attribute(self, key: str) -> None: ...
    def _get_attribute(self, key: str) -> Optional[Union[str, int, float]]: ...
    def _get_str_attribute(self, key: str) -> Optional[str]: ...
    def _get_numeric_attribute(self, key: str) -> Optional[Union[int, float]]: ...
    def _get_attributes(self) -> Mapping[str, Union[str, int, float]]: ...
    def _get_str_attributes(self) -> Mapping[str, str]: ...
    def _get_numeric_attributes(self) -> Mapping[str, Union[int, float]]: ...
    def _set_default_attributes(self, values: Mapping[str, Union[str, int, float]]) -> None: ...
    def _set_default_context_attributes(
        self,
        meta: dict[str, str],
        metrics: dict[str, Union[int, float]],
    ) -> None: ...

class SpanEvent:
    name: str
    time_unix_nano: int  # u64 in Rust; always non-negative
    attributes: dict[str, Any]
    def __init__(
        self,
        name: str,
        attributes: Optional[Mapping[str, _AttributeValueType]] = None,
        time_unix_nano: Optional[int] = None,
    ): ...
    def __repr__(self) -> str: ...
    def __iter__(self) -> Iterator[tuple[str, Any]]: ...
    def __reduce__(self) -> tuple: ...

class SpanLink:
    trace_id: int
    span_id: int
    tracestate: Optional[str]
    flags: Optional[int]
    attributes: dict[str, Any]

    def __init__(
        self,
        trace_id: int,
        span_id: int,
        tracestate: Optional[str] = None,
        flags: Optional[int] = None,
        attributes: Optional[Mapping[str, _AttributeValueType]] = None,
        _skip_validation: bool = False,
    ) -> None: ...
    def to_dict(self) -> dict[str, Any]: ...
    def __eq__(self, other: object) -> bool: ...
    def __repr__(self) -> str: ...
    def __reduce__(self) -> tuple: ...

class ResultType:
    value: int
    name: str
    RESULT_OK: ResultType
    RESULT_EXCEPTION: ResultType
    RESULT_UNDEFINED: ResultType
    def __eq__(self, other: object) -> bool: ...
    def __hash__(self) -> int: ...
    def __repr__(self) -> str: ...
    def __int__(self) -> int: ...

class EventResult:
    response_type: Any
    value: Any
    exception: Any
    def __init__(
        self,
        response_type: Any = None,
        value: Any = None,
        exception: Any = None,
    ) -> None: ...
    def __bool__(self) -> bool: ...
    def __repr__(self) -> str: ...

class EventResultDict(dict):
    def __missing__(self, key: Any) -> EventResult: ...
    def __getattr__(self, name: str) -> EventResult: ...

def has_listeners(event_id: str) -> bool: ...
def on(event_id: str, callback: Any, name: Any = None) -> None: ...
def reset(event_id: Optional[str] = None, callback: Optional[Any] = None) -> None: ...
def dispatch(event_id: str, args: Optional[tuple] = None, allow_raise: bool = False) -> None: ...
def dispatch_with_results(event_id: str, args: Optional[tuple] = None) -> EventResultDict: ...
def flatten_key_value(root_key: str, value: Any) -> dict[str, Any]: ...
def is_sequence(obj: Any) -> bool: ...
def seed() -> None: ...
def rand64bits() -> int: ...
def generate_128bit_trace_id() -> int: ...
def uuid4() -> str: ...
def process_metrics() -> tuple[int, int, int, int, int, int]:
    """Return process metrics for the calling process, sampled fresh (no cached PID/handle).

    :return: A tuple of (cpu_time_sys_ns, cpu_time_user_ns, ctx_switches_voluntary,
        ctx_switches_involuntary, num_threads, rss_bytes). The ctx-switch fields are
        negative when unavailable on the current platform.
    """
    ...

def total_memory_bytes() -> int:
    """Return total physical RAM plus swap, in bytes."""
    ...

def list_distributions(entry: str) -> list[tuple[str, str]]:
    """List the metadata directories under one sys.path entry, a directory or a zip archive.

    Only the entry is listed; no metadata is read.

    :return: ``(normalized_name, directory)`` pairs in ``importlib.metadata`` lookup order, with
        names normalized as ``importlib.metadata`` does, using underscores as separators.
    :raises RuntimeError: If the listing fails unexpectedly; never ``PanicException``.
    """
    ...

def read_distribution(entry: str, directory: str) -> Optional[tuple[Optional[str], Optional[str]]]:
    """Read the name and version of one metadata directory returned by ``list_distributions``.

    :return: ``(name, version)``, either of which is ``None`` when missing, as with
        ``importlib.metadata``; or ``None`` if the distribution is gone.
    :raises ValueError: If the metadata cannot be read or decoded.
    :raises RuntimeError: If the read fails unexpectedly; never ``PanicException``.
    """
    ...

def run_command(
    args: list[str],
    *,
    timeout: float,
    cwd: Optional[str] = None,
    input: Optional[bytes] = None,  # noqa: A002
    env: Optional[dict[str, str]] = None,
) -> tuple[int, bytes, bytes]:
    """Run a command to completion and capture its output.

    :param args: The program followed by its arguments.
    :param timeout: Seconds after which the command is terminated, then killed if it does not exit.
    :param cwd: The working directory of the command.
    :param input: Written to the command's stdin, which is then closed. Without it, stdin is empty.
    :param env: Variables added to the inherited environment.
    :return: ``(returncode, stdout, stderr)``. As with ``subprocess``, the return code is the
        negated signal number when a signal killed the command.
    :raises OSError: If the command cannot be started, e.g. ``FileNotFoundError``.
    :raises TimeoutError: If the command does not finish within ``timeout``.
    :raises ValueError: If ``timeout`` is negative or not finite.
    :raises RuntimeError: If running the command fails unexpectedly; never ``PanicException``.
    """
    ...

def scan_distributions(
    entry: str,
    module_suffixes: list[str],
    release_gil: bool = False,
) -> tuple[list[tuple[str, Optional[str], list[str], list[str]]], list[tuple[str, str]]]:
    """Scan one sys.path entry, a directory or a zip archive, for installed distributions.

    :param module_suffixes: ``importlib.machinery.all_suffixes()``, longest first.
    :param release_gil: Release the GIL during the scan; only for threads that cannot outlive
        interpreter shutdown.
    :return: ``(dists, errors)``, where each dist is ``(name, version, keys, top_level)``:
        ``version`` is ``None`` when missing, ``keys`` are the import roots it ships and
        ``top_level`` the names ``packages_distributions`` maps to it. Each error is
        ``(metadata_path, message)`` for a file that could not be decoded. Entries that
        cannot be listed have no distributions.
    :raises RuntimeError: If the scan fails unexpectedly; never ``PanicException``.
    """
    ...

class config:
    """Native config module for tracer configuration managed in Rust."""

    @staticmethod
    def get_128_bit_trace_id_enabled() -> bool:
        """Return whether 128-bit trace ID generation is enabled."""
        ...
    @staticmethod
    def set_128_bit_trace_id_enabled(val: bool) -> None:
        """Set whether 128-bit trace ID generation is enabled."""
        ...
    @staticmethod
    def get_raise() -> bool:
        """Return whether errors in event listeners should be re-raised (DD_TESTING_RAISE)."""
        ...
    @staticmethod
    def set_raise(val: bool) -> None:
        """Set whether errors in event listeners should be re-raised (DD_TESTING_RAISE)."""
        ...

# -----------------------------------------------------------------------------
# Remote configuration
# -----------------------------------------------------------------------------

class MetricNamespace:
    tracers: MetricNamespace
    profilers: MetricNamespace
    rum: MetricNamespace
    appsec: MetricNamespace
    ide_plugins: MetricNamespace
    live_debugger: MetricNamespace
    iast: MetricNamespace
    general: MetricNamespace
    telemetry: MetricNamespace
    apm: MetricNamespace
    sidecar: MetricNamespace
    civisibility: MetricNamespace
    mlobs: MetricNamespace
    ddtraceapi: MetricNamespace
    ai_guard: MetricNamespace
    debugger: MetricNamespace
    def __int__(self) -> int: ...
    def __str__(self) -> str: ...
    def __eq__(self, other: object) -> bool: ...
    def __hash__(self) -> int: ...
    def __repr__(self) -> str: ...

class MetricType:
    gauge: MetricType
    count: MetricType
    rate: MetricType
    distribution: MetricType
    def __int__(self) -> int: ...
    def __str__(self) -> str: ...
    def __eq__(self, other: object) -> bool: ...
    def __hash__(self) -> int: ...
    def __repr__(self) -> str: ...

class MetricContext:
    """Opaque handle for a registered metric context.

    Returned by :meth:`TelemetryWorker.register_metric_context` and passed to
    :meth:`TelemetryWorker.add_point`. Valid only for the worker that produced it.
    """

    ...

class ConfigurationOrigin:
    env_var: ConfigurationOrigin
    otel_env_var: ConfigurationOrigin
    code: ConfigurationOrigin
    dd_config: ConfigurationOrigin
    remote_config: ConfigurationOrigin
    default: ConfigurationOrigin
    local_stable_config: ConfigurationOrigin
    fleet_stable_config: ConfigurationOrigin
    calculated: ConfigurationOrigin
    unknown: ConfigurationOrigin
    def __int__(self) -> int: ...
    def __str__(self) -> str: ...
    def __eq__(self, other: object) -> bool: ...
    def __hash__(self) -> int: ...
    def __repr__(self) -> str: ...

class LogLevel:
    ERROR: LogLevel
    WARN: LogLevel
    DEBUG: LogLevel
    def __int__(self) -> int: ...
    def __str__(self) -> str: ...
    def __eq__(self, other: object) -> bool: ...
    def __hash__(self) -> int: ...
    def __repr__(self) -> str: ...

class RemoteConfigProduct:
    """A remote-config product. One class attribute per libdatadog product.

    Constructed natively; compare/hash by variant. ``str()`` yields the wire
    name (e.g. ``"ASM_FEATURES"``); ``int()`` yields the discriminant.
    """

    AgentConfig: RemoteConfigProduct
    AgentTask: RemoteConfigProduct
    ApmTracing: RemoteConfigProduct
    Asm: RemoteConfigProduct
    AsmData: RemoteConfigProduct
    AsmDd: RemoteConfigProduct
    AsmFeatures: RemoteConfigProduct
    FfeFlags: RemoteConfigProduct
    LiveDebugging: RemoteConfigProduct
    LiveDebuggingSymbolDb: RemoteConfigProduct
    Debug: RemoteConfigProduct
    ApmProfiling: RemoteConfigProduct

    def __int__(self) -> int: ...
    def __str__(self) -> str: ...
    def __eq__(self, other: object) -> bool: ...
    def __hash__(self) -> int: ...
    def __repr__(self) -> str: ...

class RemoteConfigCapabilities:
    """A remote-config capability bit. One class attribute per libdatadog
    capability; ``int()`` yields the bit position the client encodes.
    """

    AsmActivation: RemoteConfigCapabilities
    AsmIpBlocking: RemoteConfigCapabilities
    AsmDdRules: RemoteConfigCapabilities
    AsmExclusions: RemoteConfigCapabilities
    AsmRequestBlocking: RemoteConfigCapabilities
    AsmResponseBlocking: RemoteConfigCapabilities
    AsmUserBlocking: RemoteConfigCapabilities
    AsmCustomRules: RemoteConfigCapabilities
    AsmCustomBlockingResponse: RemoteConfigCapabilities
    AsmTrustedIps: RemoteConfigCapabilities
    AsmApiSecuritySampleRate: RemoteConfigCapabilities
    ApmTracingSampleRate: RemoteConfigCapabilities
    ApmTracingLogsInjection: RemoteConfigCapabilities
    ApmTracingHttpHeaderTags: RemoteConfigCapabilities
    ApmTracingCustomTags: RemoteConfigCapabilities
    AsmProcessorOverrides: RemoteConfigCapabilities
    AsmCustomDataScanners: RemoteConfigCapabilities
    AsmExclusionData: RemoteConfigCapabilities
    ApmTracingEnabled: RemoteConfigCapabilities
    ApmTracingDataStreamsEnabled: RemoteConfigCapabilities
    AsmRaspSqli: RemoteConfigCapabilities
    AsmRaspLfi: RemoteConfigCapabilities
    AsmRaspSsrf: RemoteConfigCapabilities
    AsmRaspShi: RemoteConfigCapabilities
    AsmRaspXxe: RemoteConfigCapabilities
    AsmRaspRce: RemoteConfigCapabilities
    AsmRaspNosqli: RemoteConfigCapabilities
    AsmRaspXss: RemoteConfigCapabilities
    ApmTracingSampleRules: RemoteConfigCapabilities
    CsmActivation: RemoteConfigCapabilities
    AsmAutoUserInstrumMode: RemoteConfigCapabilities
    AsmEndpointFingerprint: RemoteConfigCapabilities
    AsmSessionFingerprint: RemoteConfigCapabilities
    AsmNetworkFingerprint: RemoteConfigCapabilities
    AsmHeaderFingerprint: RemoteConfigCapabilities
    AsmTruncationRules: RemoteConfigCapabilities
    AsmRaspCmdi: RemoteConfigCapabilities
    ApmTracingEnableDynamicInstrumentation: RemoteConfigCapabilities
    ApmTracingEnableExceptionReplay: RemoteConfigCapabilities
    ApmTracingEnableCodeOrigin: RemoteConfigCapabilities
    ApmTracingEnableLiveDebugging: RemoteConfigCapabilities
    AsmDdMulticonfig: RemoteConfigCapabilities
    AsmTraceTaggingRules: RemoteConfigCapabilities
    AsmExtendedDataCollection: RemoteConfigCapabilities
    ApmTracingMulticonfig: RemoteConfigCapabilities
    FfeFlagConfigurationRules: RemoteConfigCapabilities
    DdDataStreamsTransactionExtractors: RemoteConfigCapabilities
    LlmObsActivation: RemoteConfigCapabilities
    def __int__(self) -> int: ...
    def __str__(self) -> str: ...
    def __eq__(self, other: object) -> bool: ...
    def __hash__(self) -> int: ...
    def __repr__(self) -> str: ...

class RemoteConfigChange:
    """A single remote-config change handed to Python.

    ``content`` is the raw unparsed config bytes for an add/update, or ``None``
    to signal a removal.
    """

    @property
    def path(self) -> str: ...
    @property
    def product(self) -> RemoteConfigProduct: ...
    @property
    def config_id(self) -> str: ...
    @property
    def name(self) -> str: ...
    @property
    def version(self) -> int: ...
    @property
    def content(self) -> Optional[bytes]: ...

class RemoteConfigReader:
    """Consumer side of the cross-process broadcast (forked children).

    Reads the manifest + contents the origin publishes to shared memory and
    diffs successive snapshots into changes.
    """

    def wait_for_change(self, timeout_ms: int) -> bool:
        """Block until the origin notifies or ``timeout_ms`` elapses.

        Returns ``True`` if woken by a notification, ``False`` on timeout. On
        Linux this is a futex wait on the manifest generation word; elsewhere it
        polls.
        """
        ...
    def read(self, enabled_products: list[str]) -> Optional[list[RemoteConfigChange]]:
        """Return the changes since the last read (removals first).

        None means no consistent snapshot could be read (e.g. the origin was
        compacting the shared memory); the next read retries from the same state.

        ``enabled_products`` are the wire names the caller currently subscribes
        to; configs for other products are withheld so they are re-emitted once
        their product is enabled.
        """
        ...
    def reset(self) -> None:
        """Forget delivered state so the next ``read()`` returns the full snapshot."""
        ...

REMOTE_CONFIG_AGENTLESS_SUPPORTED: bool
"""Whether this build supports agentless Remote Config (False in serverless builds)."""

class RemoteConfigClient:
    """Native single-target remote config client (origin process).

    Children consume published configs via :class:`RemoteConfigReader` instead.

    Passing ``api_key`` (together with ``site`` and ``hostname``) selects agentless
    mode: configs are fetched from ``config.<site>`` rather than from the agent.

    ``config_root`` and ``director_root`` are raw signed TUF root metadata that replace the
    roots libdatadog embeds for the site. This is mostly for testing. They apply to agentless mode only.
    """

    def __new__(
        cls,
        runtime: SharedRuntime,
        *,
        agent_url: str,
        tracer_version: str,
        client_id: str,
        runtime_id: str,
        service: str,
        env: str,
        app_version: str,
        language: Optional[str] = None,
        tags: Optional[list[tuple[str, str]]] = None,
        process_tags: Optional[list[tuple[str, str]]] = None,
        timeout_ms: int = 5000,
        test_session_token: Optional[str] = None,
        site: Optional[str] = None,
        api_key: Optional[str] = None,
        hostname: Optional[str] = None,
        config_root: Optional[str] = None,
        director_root: Optional[str] = None,
    ) -> RemoteConfigClient: ...
    def add_capabilities(self, capabilities: list[RemoteConfigCapabilities]) -> None:
        """Add capabilities the client advertises to the agent."""
        ...
    def update_capabilities(
        self,
        mask: list[RemoteConfigCapabilities],
        capabilities: list[RemoteConfigCapabilities],
    ) -> None:
        """Replace the capabilities within ``mask`` by ``capabilities`` (can clear bits, unlike add_capabilities)."""
        ...
    def fetch(
        self, products: list[RemoteConfigProduct], extra_services: list[str]
    ) -> Optional[list[RemoteConfigChange]]:
        """Perform a single fetch against the agent and return the per-poll changes.

        None means the agent replied that nothing changed.
        """
        ...
    def poll(self, products: list[RemoteConfigProduct], extra_services: list[str]) -> list[RemoteConfigChange]:
        """Like fetch, but returns no changes rather than None when nothing changed.

        Kept for the callers that expect a list, such as test harnesses outside
        this repository.
        """
        ...
    def set_config_state(self, path: str, error: Optional[str] = None) -> None:
        """Acknowledge (``error=None``) or report an error for an applied config."""
        ...
    def get_client_id(self) -> str:
        """The remote config client id (a UUID); stable for the process lifetime."""
        ...
    def get_refresh_interval(self) -> float:
        """Seconds to wait before the next poll.

        Agentless mode follows the interval the backend recommends, refreshed on
        every successful fetch; against the agent this is a fixed default.
        """
        ...
    def enable_shared_memory(self) -> None:
        """Enable cross-process broadcast. Call on the origin before forking."""
        ...
    def make_reader(self) -> RemoteConfigReader:
        """Create a reader over the inherited broadcast segments (forked child)."""
        ...

# -----------------------------------------------------------------------------
# HTTP client
# -----------------------------------------------------------------------------

class HttpResponse:
    """An HTTP response. Immutable; safe to share across threads."""

    @property
    def status_code(self) -> int: ...
    @property
    def headers(self) -> list[tuple[str, str]]:
        """Response headers as a list preserving insertion order and duplicates.

        Multiple ``Set-Cookie`` headers, for example, are kept as distinct
        list entries.
        """
        ...
    def body(self) -> bytes:
        """Return the response body as ``bytes``.

        Responses are not decompressed regardless of ``Content-Encoding``.
        Repeated calls return the same ``bytes`` object (memoized).
        """
        ...
    def header(self, name: str) -> Optional[str]:
        """Case-insensitive header lookup; returns the first matching value."""
        ...

_HTTPClientT = TypeVar("_HTTPClientT", bound="HTTPClient")

class HTTPClient:
    """A pooled, base-URL HTTP client.

    Construct with a base URL; request methods take a relative path joined onto
    it. ``headers`` are default headers merged into every request (per-request
    headers override by name). The GIL is released for the duration of every
    HTTP I/O call, and instances are safe to share across threads (connections
    are pooled internally).

    ``runtime`` is a :class:`SharedRuntime`. Application code should use
    :class:`ddtrace.internal.http_client.HTTPClient`, a subclass that injects the
    process-wide runtime automatically:

        >>> from ddtrace.internal.http_client import HTTPClient
        >>> client = HTTPClient("http://localhost:8126", headers=[("Datadog-Meta-Lang", "python")])
        >>> info = client.get("/info").body()

    ``base_url`` is ``scheme://host[:port][/prefix]`` (``http`` / ``https``) or
    ``unix:///path/to.sock``. For UDS the request host is fixed to ``localhost``.

    Behavioral notes:

    - Redirects are followed automatically (up to 10).
    - ``HTTP_PROXY`` / ``HTTPS_PROXY`` / ``NO_PROXY`` environment variables are
      honored.
    - Response bodies are not decompressed; ``Content-Encoding`` is preserved
      verbatim.
    """

    def __new__(
        cls: type[_HTTPClientT],
        base_url: str,
        *,
        runtime: SharedRuntime,
        timeout_ms: int = 2000,
        headers: Optional[Iterable[tuple[str, str]]] = None,
        max_retries: int = 0,
        retry_initial_delay_ms: int = 100,
        retry_jitter: bool = True,
        treat_http_errors_as_errors: bool = True,
    ) -> _HTTPClientT:
        """Build a client bound to ``runtime``.

        :param max_retries: number of retries after the first attempt (``0`` =
            no retry). libdd retries all non-``InvalidConfig`` errors including
            4xx/5xx; combine with ``treat_http_errors_as_errors=False`` for
            "no retry on 4xx".
        :param retry_initial_delay_ms: backoff before the first retry (doubles
            each subsequent retry). Only applies when ``max_retries > 0``.
        :param retry_jitter: randomize the backoff delay. Only applies when
            ``max_retries > 0``.
        :param treat_http_errors_as_errors: when ``True`` (default), HTTP 4xx/5xx
            raise :class:`RequestFailedError`; when ``False`` they are returned
            as regular :class:`HttpResponse` objects.
        """
        ...
    def get(
        self,
        path: str,
        *,
        headers: Optional[Iterable[tuple[str, str]]] = None,
        timeout_ms: Optional[int] = None,
    ) -> HttpResponse: ...
    def head(
        self,
        path: str,
        *,
        headers: Optional[Iterable[tuple[str, str]]] = None,
        timeout_ms: Optional[int] = None,
    ) -> HttpResponse: ...
    def delete(
        self,
        path: str,
        *,
        headers: Optional[Iterable[tuple[str, str]]] = None,
        timeout_ms: Optional[int] = None,
    ) -> HttpResponse: ...
    def post(
        self,
        path: str,
        *,
        headers: Optional[Iterable[tuple[str, str]]] = None,
        body: Optional[bytes] = None,
        timeout_ms: Optional[int] = None,
    ) -> HttpResponse: ...
    def put(
        self,
        path: str,
        *,
        headers: Optional[Iterable[tuple[str, str]]] = None,
        body: Optional[bytes] = None,
        timeout_ms: Optional[int] = None,
    ) -> HttpResponse: ...
    def patch(
        self,
        path: str,
        *,
        headers: Optional[Iterable[tuple[str, str]]] = None,
        body: Optional[bytes] = None,
        timeout_ms: Optional[int] = None,
    ) -> HttpResponse: ...

class HttpClientError(Exception):
    """Base class for all native HTTP client errors.

    Catch this to handle any failure from an :class:`HTTPClient` request. The
    granular subclasses are :class:`ConnectionFailedError`,
    :class:`TimedOutError`, :class:`RequestFailedError`,
    :class:`InvalidConfigError`, and :class:`HttpIoError`.

    Subclassable from Python:

        >>> class MyError(HttpClientError): ...

    Example exception handling:

        >>> try:
        ...     resp = client.send(req)
        ... except TimedOutError:
        ...     ...  # retry or surface
        ... except ConnectionFailedError as e:
        ...     ...  # cannot reach server
        ... except RequestFailedError as e:
        ...     status = e.status  # int
        ...     body = e.body  # str (lossy-UTF-8 decoded by libdd)
        ... except HttpClientError:
        ...     ...  # fall-through
    """

class ConnectionFailedError(HttpClientError):
    """TCP/socket connection to the server could not be established."""

class TimedOutError(HttpClientError):
    """The request exceeded its configured timeout."""

class RequestFailedError(HttpClientError):
    """The server returned an HTTP 4xx/5xx status code.

    Only raised when ``treat_http_errors_as_errors=True`` (the default).
    """

    status: int
    body: str  # NOTE: binary bodies are lossy-UTF-8 decoded; not byte-perfect.

class InvalidConfigError(HttpClientError):
    """The client/request configuration was invalid (e.g. zero timeout,
    both body and multipart parts set on the same request).
    """

class HttpIoError(HttpClientError):
    """An I/O error occurred during the request (truncated response,
    connection reset, etc.).
    """

def safe_contextvar_set(var: contextvars.ContextVar[Any], value: Any) -> None: ...

class Product:
    APM: Product
    CI_VISIBILITY: Product
    LLMOBS: Product

def _get_execution_value(key: Product, default: Any = None) -> Any: ...
def _set_execution_value(key: Product, value: Any) -> contextvars.Token[Any]: ...
def _reset_execution_value(key: Product, token: contextvars.Token[Any]) -> None: ...

class BaseContextProvider(abc.ABC):
    """A ``ContextProvider`` is an interface that provides the blueprint
    for a callable class, capable to retrieve the current active
    ``Context`` instance. Context providers must inherit this class
    and implement:
    * the ``active`` method, that returns the current active ``Context``
    * the ``activate`` method, that sets the current active ``Context``

    NOTE: at runtime this is a plain pyclass, not an ``abc.ABCMeta`` type --
    direct instantiation still raises (via a ``__new__`` that always errors),
    but incomplete subclasses aren't rejected at class-definition time, only
    when the unimplemented ``_has_active_context``/``active`` are called.
    Declared as ``abc.ABC`` here so type checkers keep flagging both cases the
    same as they did before this class moved to Rust.
    """

    @abc.abstractmethod
    def _has_active_context(self) -> bool: ...
    def activate(self, ctx: Optional[ActiveTrace]) -> None: ...
    @abc.abstractmethod
    def active(self) -> Optional[ActiveTrace]: ...
    def __call__(self, *args: Any, **kwargs: Any) -> Optional[ActiveTrace]: ...

class DefaultContextProvider(BaseContextProvider):
    """Context provider that retrieves contexts from a context variable.

    It is suitable for synchronous programming and for asynchronous executors
    that support contextvars.
    """

    def __init__(self, *, product: Product = Product.APM) -> None: ...
    def _has_active_context(self) -> bool: ...
    def activate(self, ctx: Optional[ActiveTrace]) -> None: ...
    def active(self) -> Optional[ActiveTrace]: ...
    def _update_active(self, span: Span) -> Optional[ActiveTrace]: ...

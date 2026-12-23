from collections.abc import AsyncGenerator
from collections.abc import Mapping
from contextlib import contextmanager
import functools
import inspect
from inspect import iscoroutinefunction
from inspect import unwrap
from itertools import chain
import json
import logging
import os
from os import getpid
from typing import Any
from typing import Callable
from typing import Optional
from typing import TypeVar
from typing import Union
from typing import cast

from ddtrace._trace.context import Context
from ddtrace._trace.context import _get_runtime_identity_generation
from ddtrace._trace.context import _set_runtime_identity_generation
from ddtrace._trace.processor import SpanAggregator
from ddtrace._trace.processor import SpanProcessor
from ddtrace._trace.processor import TopLevelSpanProcessor
from ddtrace._trace.processor import TraceProcessor
from ddtrace._trace.processor.endpoint_call_counter import EndpointCallCounterProcessor
from ddtrace._trace.processor.resource_renaming import ResourceRenamingProcessor
from ddtrace._trace.provider import BaseContextProvider
from ddtrace._trace.provider import DefaultContextProvider
from ddtrace._trace.span import _RUNTIME_IDENTITY_GENERATION_KEY
from ddtrace._trace.span import Span
from ddtrace._trace.types import _AttributeValueType
from ddtrace.constants import _HOSTNAME_KEY
from ddtrace.constants import ENV_KEY
from ddtrace.constants import PID
from ddtrace.constants import VERSION_KEY
from ddtrace.internal import atexit
from ddtrace.internal import core
from ddtrace.internal import debug
from ddtrace.internal import forksafe
from ddtrace.internal import hostname
from ddtrace.internal._runtime_id import get_runtime_id
from ddtrace.internal.constants import _SERVICE_SOURCE
from ddtrace.internal.constants import COMPONENT
from ddtrace.internal.constants import LOG_ATTR_ENV
from ddtrace.internal.constants import LOG_ATTR_SERVICE
from ddtrace.internal.constants import LOG_ATTR_SPAN_ID
from ddtrace.internal.constants import LOG_ATTR_TRACE_ID
from ddtrace.internal.constants import LOG_ATTR_VALUE_EMPTY
from ddtrace.internal.constants import LOG_ATTR_VALUE_ZERO
from ddtrace.internal.constants import LOG_ATTR_VERSION
from ddtrace.internal.constants import SAMPLING_DECISION_TRACE_TAG_KEY
from ddtrace.internal.constants import SPAN_API_DATADOG
from ddtrace.internal.constants import SPAN_API_OTEL
from ddtrace.internal.constants import TRACE_SOURCE_PROPAGATION_KEY
from ddtrace.internal.hostname import get_hostname
from ddtrace.internal.logger import get_logger
from ddtrace.internal.native import PyTracerMetadata
from ddtrace.internal.native import store_metadata
from ddtrace.internal.native_exceptions import is_panic_exception
from ddtrace.internal.peer_service.processor import PeerServiceProcessor
from ddtrace.internal.schema.processor import BaseServiceProcessor
from ddtrace.internal.serverless import supports_runtime_identity_refresh
from ddtrace.internal.service import ServiceStatusError
from ddtrace.internal.settings._config import config
from ddtrace.internal.settings.asm import config as asm_config
from ddtrace.internal.settings.peer_service import _ps_config
from ddtrace.internal.settings.standalone import standalone_config
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE
from ddtrace.internal.telemetry.metrics import get_metric_recorder
from ddtrace.internal.threads import Lock
from ddtrace.internal.utils import _get_metas_to_propagate
from ddtrace.internal.utils.deprecations import DDTraceDeprecationWarning
from ddtrace.internal.utils.deprecations import deprecate
from ddtrace.internal.utils.formats import format_trace_id
from ddtrace.internal.utils.tracer_debug_info import TracerDebugInfo
from ddtrace.internal.writer import AgentWriterInterface
from ddtrace.internal.writer import HTTPWriter
from ddtrace.version import __version__


log = get_logger(__name__)


AnyCallable = TypeVar("AnyCallable", bound=Callable)


def _function_has_class_scope(f: Callable) -> bool:
    """Return True if ``f`` is a method defined directly on a class (not a nested local function)."""
    qualname_parts = f.__qualname__.split(".")
    return len(qualname_parts) > 1 and qualname_parts[-2] != "<locals>"


_SEGMENT_NEW = get_metric_recorder(
    TELEMETRY_NAMESPACE.TRACERS, "trace_segments_created", tags=(("new_continued", "new"),)
)
_SEGMENT_CONTINUED = get_metric_recorder(
    TELEMETRY_NAMESPACE.TRACERS, "trace_segments_created", tags=(("new_continued", "continued"),)
)


def _wrap_span_name_with_class(f: Callable) -> str:
    """Return the span name for ``f`` including the class scope, stripping any ``<locals>`` prefix."""
    qualname_parts = f.__qualname__.split(".")
    try:
        local_scope_index = len(qualname_parts) - 1 - qualname_parts[::-1].index("<locals>")
    except ValueError:
        scoped_qualname = f.__qualname__
    else:
        scoped_qualname = ".".join(qualname_parts[local_scope_index + 1 :])
    return f"{f.__module__}.{scoped_qualname}"


def _default_wrap_span_name(f: Callable) -> str:
    # Functions defined in local scopes always use the plain name.
    if not _function_has_class_scope(f):
        return f"{f.__module__}.{f.__name__}"

    if config._trace_wrap_span_name_include_class:
        return _wrap_span_name_with_class(f)

    deprecate(
        prefix="The default span name for @tracer.wrap on methods does not include the class name",
        message=(
            "In a future major release the span name will be "
            f"'{_wrap_span_name_with_class(f)}' instead of '{f.__module__}.{f.__name__}'. "
            "Opt in now by setting DD_TRACE_WRAP_SPAN_NAME_INCLUDE_CLASS=true."
        ),
        removal_version="5.0.0",
        category=DDTraceDeprecationWarning,
    )
    return f"{f.__module__}.{f.__name__}"


def _default_span_processors_factory(
    profiling_span_processor: EndpointCallCounterProcessor,
) -> list[SpanProcessor]:
    """Construct the default list of span processors to use."""
    span_processors: list[SpanProcessor] = []
    span_processors += [TopLevelSpanProcessor()]

    if config._trace_resource_renaming_enabled:
        span_processors.append(ResourceRenamingProcessor())

    span_processors.append(profiling_span_processor)

    return span_processors


class Tracer:
    """
    Tracer is used to create, sample and submit spans that measure the
    execution time of sections of code.

    If you're running an application that will serve a single trace per thread,
    you can use the global tracer instance::

        from ddtrace.trace import tracer
        trace = tracer.trace('app.request', 'web-server').finish()
    """

    SHUTDOWN_TIMEOUT = 5
    _instance = None

    def __init__(self) -> None:
        """
        Create a new ``Tracer`` instance. A global tracer is already initialized
        for common usage, so there is no need to initialize your own ``Tracer``.
        """

        # Do not set self._instance if this is a subclass of Tracer. Here we only want
        # to reference the global instance.
        if type(self) is Tracer:
            if Tracer._instance is None:
                Tracer._instance = self
            else:
                log.error(
                    "Initializing multiple Tracer instances is not supported. Use ``ddtrace.trace.tracer`` instead.",
                )

        # globally set tags
        self._tags = config.tags.copy()

        # Stores custom wrappers executed by tracer.wrap()
        self._wrap_executor = None

        # Runtime id used for associating data collected during runtime to
        # traces
        self._pid = getpid()

        self.enabled = config._tracing_enabled
        self.context_provider: BaseContextProvider = DefaultContextProvider()

        if standalone_config.apm_opt_out:
            self.enabled = False
        # Direct link to the appsec processor
        self._endpoint_call_counter_span_processor = EndpointCallCounterProcessor()
        self._span_processors = _default_span_processors_factory(self._endpoint_call_counter_span_processor)
        self._span_aggregator = SpanAggregator(
            partial_flush_enabled=config._partial_flush_enabled,
            partial_flush_min_spans=config._partial_flush_min_spans,
            dd_processors=[PeerServiceProcessor(_ps_config), BaseServiceProcessor()],
            tracer_tags=self._tags,
        )

        # Ensure that tracer exit hooks are registered and unregistered once per instance
        forksafe.register_before_fork(self._sample_before_fork)
        atexit.register(self._atexit)
        atexit.register_on_exit_signal(self._atexit)
        forksafe.register(self._child_after_fork)

        self._shutdown_lock = Lock()
        # Reentrant because the exit-signal handler can run shutdown() on a thread that holds it.
        self._post_fork_lock = forksafe.RLock()
        self._post_fork_writer_pending = False
        self._shutting_down = False
        self._new_process = False

        self._store_metadata()

    def _store_metadata(self) -> None:
        metadata = PyTracerMetadata(
            runtime_id=get_runtime_id(),
            tracer_version=__version__,
            hostname=get_hostname(),
            service_name=config.service or None,
            service_env=config.env or None,
            service_version=config.version or None,
            process_tags=None,
            container_id=None,
        )
        try:
            self._config_on_disk = store_metadata(metadata)
        except Exception as e:
            log.debug("Failed to store the configuration on disk", extra=dict(error=e))

    @property
    def _agent_url(self) -> Optional[str]:
        if isinstance(self._span_aggregator.writer, (HTTPWriter, AgentWriterInterface)):
            # For HTTPWriter, and AgentWriterInterface, we can return the intake_url directly
            return self._span_aggregator.writer.intake_url
        return None

    @_agent_url.setter
    def _agent_url(self, value: str):
        if isinstance(self._span_aggregator.writer, (HTTPWriter, AgentWriterInterface)):
            self._span_aggregator.writer.intake_url = value

    def _atexit(self) -> None:
        key = "ctrl-break" if os.name == "nt" else "ctrl-c"
        try:
            log.debug(
                "Waiting %d seconds for tracer to finish. Hit %s to quit.",
                self.SHUTDOWN_TIMEOUT,
                key,
            )
        except Exception:  # nosec: B110
            pass
        self.shutdown(timeout=self.SHUTDOWN_TIMEOUT)

    def sample(self, span):
        self._sampler.sample(span)

    def _sample_before_fork(self) -> None:
        span = self.current_root_span()
        if span is not None and span.context.sampling_priority is None:
            self.sample(span)

    @contextmanager
    def _activate_context(self, context: Optional[Context]):
        prev_active = self.context_provider.active()
        if context is not None:
            context._reactivate = True
        self.context_provider.activate(context)
        try:
            yield
        finally:
            if context is not None:
                context._reactivate = False
            self.context_provider.activate(prev_active)

    @property
    def data_streams_processor(self):
        from ddtrace.internal.datastreams import data_streams_processor

        deprecate(
            prefix="Tracer.data_streams_processor is deprecated",
            message="Use ddtrace.data_streams.data_streams_processor() instead.",
            removal_version="5.0.0",
            category=DDTraceDeprecationWarning,
        )
        return data_streams_processor()

    @data_streams_processor.setter
    def data_streams_processor(self, value):
        deprecate(
            prefix="Setting Tracer.data_streams_processor is unsupported",
            removal_version="5.0.0",
            category=DDTraceDeprecationWarning,
        )

    @property
    def _sampler(self):
        return self._span_aggregator.sampling_processor.sampler

    @_sampler.setter
    def _sampler(self, value):
        self._span_aggregator.sampling_processor.sampler = value

    @property
    def debug_logging(self):
        return log.isEnabledFor(logging.DEBUG)

    def current_trace_context(self, *args, **kwargs) -> Optional[Context]:
        """Return the context for the current trace.

        If there is no active trace then None is returned.
        """
        active = self.context_provider.active()
        if isinstance(active, Context):
            return active
        elif isinstance(active, Span):
            return active.context
        return None

    def get_log_correlation_context(self, active: Optional[Union[Context, Span]] = None) -> dict[str, str]:
        """Retrieves the data used to correlate a log with the current active trace.
        Generates a dictionary for custom logging instrumentation including the trace id and
        span id of the current active span, as well as the configured service, version, and environment names.
        If there is no active span, a dictionary with an empty string for each value will be returned.
        """
        if active is None and (self.enabled or standalone_config.apm_opt_out):
            active = self.context_provider.active()

        span_id = trace_id = LOG_ATTR_VALUE_ZERO
        if active:
            span_id = str(active.span_id) if active.span_id else span_id
            trace_id = format_trace_id(active.trace_id) if active.trace_id else trace_id

        log_context = {
            LOG_ATTR_TRACE_ID: trace_id,
            LOG_ATTR_SPAN_ID: span_id,
            LOG_ATTR_SERVICE: config.service or LOG_ATTR_VALUE_EMPTY,
            LOG_ATTR_VERSION: config.version or LOG_ATTR_VALUE_EMPTY,
            LOG_ATTR_ENV: config.env or LOG_ATTR_VALUE_EMPTY,
        }
        core.dispatch("trace.log_correlation_context", (log_context,))
        return log_context

    def configure(
        self,
        context_provider: Optional[BaseContextProvider] = None,
        compute_stats_enabled: Optional[bool] = None,
        appsec_enabled: Optional[bool] = None,
        appsec_enabled_origin: Optional[str] = "",
        iast_enabled: Optional[bool] = None,
        apm_tracing_disabled: Optional[bool] = None,
        trace_processors: Optional[list[TraceProcessor]] = None,
    ) -> None:
        """Configure a Tracer.

        :param object context_provider: The ``ContextProvider`` that will be used to retrieve
            automatically the current call context. This is an advanced option that usually
            doesn't need to be changed from the default value.
        :param bool appsec_enabled: Reflects the AppSec (ASM) state on the tracer: it updates
            ``asm_config._asm_enabled`` and forces the trace writer to a payload format compatible
            with ASM metadata. It does NOT start the WAF span processor on its own. AppSec is
            activated via ``DD_APPSEC_ENABLED`` (product startup) or remote configuration, both of
            which register the processor through ``load_appsec()`` before reconfiguring the tracer.
        :param bool iast_enabled: Enables IAST support for the tracer
        :param bool apm_tracing_disabled: When APM tracing is disabled ensures ASM support is still enabled.
        :param list[TraceProcessor] trace_processors: This parameter sets TraceProcessor (ex: TraceFilters).
           Trace processors are used to modify and filter traces based on certain criteria.
        """

        if appsec_enabled is not None:
            asm_config._asm_enabled = appsec_enabled
        if appsec_enabled_origin:
            asm_config._asm_enabled_origin = appsec_enabled_origin  # type: ignore[assignment]

        if iast_enabled is not None:
            asm_config._iast_enabled = iast_enabled

        if apm_tracing_disabled is not None:
            standalone_config.apm_tracing_enabled = not apm_tracing_disabled

        if standalone_config.apm_opt_out:
            config._tracing_enabled = self.enabled = False
            log.debug("Standalone mode is enabled, traces will be rate limited at 1 trace per minute")
        elif standalone_config.apm_tracing_enabled:
            config._tracing_enabled = self.enabled = True

        if compute_stats_enabled is not None:
            config._trace_compute_stats = compute_stats_enabled

        if any(
            x is not None
            for x in [
                trace_processors,
                compute_stats_enabled,
                appsec_enabled,
                iast_enabled,
                apm_tracing_disabled,
            ]
        ):
            self._recreate(
                trace_processors,
                compute_stats_enabled,
                standalone_config.apm_opt_out,
                appsec_enabled,
                reset_buffer=False,
            )

        if context_provider is not None:
            self.context_provider = context_provider

    def _generate_diagnostic_logs(self):
        if config._debug_mode or config._startup_logs_enabled:
            try:
                tracer_debug_info = TracerDebugInfo(
                    writer=self._span_aggregator.writer,
                    sampling_rules=self._sampler.rules,
                    tags=self._tags,
                    partial_flush_enabled=self._span_aggregator.partial_flush_enabled,
                    partial_flush_min_spans=self._span_aggregator.partial_flush_min_spans,
                )
                info = debug.collect(tracer_debug_info)
                # Values JSON cannot encode, such as an object set as a configuration value, use their str().
                info_json = json.dumps(info, default=str)
            except Exception as e:
                msg = "Failed to collect start-up logs: %s" % e
                self._log_compat(logging.WARNING, "- DATADOG TRACER DIAGNOSTIC - %s" % msg)
            else:
                msg = "- DATADOG TRACER CONFIGURATION - %s" % info_json
                if log.isEnabledFor(logging.INFO):
                    self._log_compat(logging.INFO, msg)
                elif config._startup_logs_enabled and log.manager.disable < logging.INFO:
                    # DD_TRACE_STARTUP_LOGS asks for the configuration even when the ddtrace logger level,
                    # which inherits the WARNING default of the root logger, filters out INFO records.
                    log.handle(log.makeRecord(log.name, logging.INFO, __file__, 0, msg, (), None))

                # Always log errors since we're either in debug_mode or start up logs
                # are enabled.
                agent_error = info.get("agent_error")
                if agent_error:
                    msg = "- DATADOG TRACER DIAGNOSTIC - %s" % agent_error
                    self._log_compat(logging.WARNING, msg)

    def _child_after_fork(self):
        self._pid = getpid()
        # The rebuild below takes the aggregator lock, which the parent might have forked while
        # another of its threads held it.
        self._span_aggregator.reset_lock_after_fork()
        self._span_aggregator.reset_trace_buffer_after_fork()
        # Rebuild the inherited writer here rather than on the first span start, so that no
        # application thread starts the writer thread. Process managers that close inherited
        # file descriptors after the fork, like Celery, pause the native runtime around the
        # sweep (see the Celery integration).
        self._post_fork_writer_pending = True
        try:
            self._ensure_post_fork_writer()
        except Exception:
            log.error("Failed to rebuild the trace writer after fork", exc_info=True)
            # Do not leave the rebuild to the span start path.
            self._post_fork_writer_pending = False
        self._new_process = True
        self._store_metadata()
        # Re-dispatch activation post-fork: native code clears profiler span links; inherited context is unchanged.
        active = self.context_provider.active()
        if active is not None:
            core.dispatch("ddtrace.context_provider.activate", (self.context_provider, active))

    def _ensure_post_fork_writer(self) -> bool:
        """Recreate the inherited writer once after a fork."""
        if not self._post_fork_writer_pending:
            return False
        with self._post_fork_lock:
            if not self._post_fork_writer_pending:
                return False
            # With identity refresh (MicroVM or SnapStart), shutdown(timeout) can stop waiting for this lock and
            # finish while a retried refresh rebuild runs, so skip a rebuild nothing would stop, and stop one that
            # shutdown missed.
            refreshable = supports_runtime_identity_refresh()
            if refreshable and self._shutting_down:
                return False
            try:
                self._recreate(reset_buffer=False, flush_writer=False)
            except BaseException as e:
                # With identity refresh this retries a failed refresh rebuild from the app's span start: keep it pending
                # instead of failing the span start.
                if not refreshable or not (isinstance(e, Exception) or is_panic_exception(e)):
                    raise
                log.warning("Failed to rebuild the trace writer, retrying on the next span start", exc_info=True)
                return False
            self._post_fork_writer_pending = False
            if refreshable and self._shutting_down:
                self._stop_replacement_writer()
            return True

    def _refresh_runtime_identity(self, _runtime_id: str) -> None:
        """Swap in a new trace writer and drop pre-refresh trace state after a MicroVM or SnapStart identity refresh,
        so nothing from the snapshot reports under the new runtime ID.

        A failed rebuild is retried on the next span start, and a replacement that races shutdown() is stopped.
        """
        with self._post_fork_lock:
            if self._shutting_down:
                return
            stale_generation = self._span_aggregator._runtime_identity_generation
            # Mark pending before _recreate publishes the new generation, so a span start that observes it
            # also observes the pending rebuild if _recreate fails.
            self._post_fork_writer_pending = True
            try:
                self._recreate(reset_buffer=True, drop_buffered_traces=True)
            except BaseException as e:
                # The generation may already have advanced, and the span-start retry doesn't detach.
                self._detach_stale_context(stale_generation)
                if not is_panic_exception(e):
                    raise
                log.warning("Failed to rebuild the trace writer after a runtime identity refresh", exc_info=True)
                return
            finally:
                self._store_metadata()
            self._post_fork_writer_pending = False
            if self._shutting_down:
                self._stop_replacement_writer()
                return
            self._detach_stale_context(stale_generation)

    def _stop_replacement_writer(self) -> None:
        # Caller holds _post_fork_lock and just installed a writer that shutdown() will not stop.
        writer = self._span_aggregator.writer
        try:
            writer.stop(self.SHUTDOWN_TIMEOUT)
        except ServiceStatusError:
            shutdown_exporter = getattr(writer, "shutdown_exporter", None)
            if shutdown_exporter is not None:
                shutdown_exporter()

    def _detach_stale_context(self, stale_generation: Optional[int] = None) -> None:
        # The /run hook fires before request-header extraction, so an active context
        # belongs to the snapshot rather than the request that triggered the refresh.
        active = self.context_provider.active()
        current_generation = self._span_aggregator._runtime_identity_generation
        if isinstance(active, Span):
            # Without per-span generations (SnapStart), any span active at the refresh is from the snapshot.
            if (
                current_generation is None
                or active._get_ctx_item(_RUNTIME_IDENTITY_GENERATION_KEY) != current_generation
            ):
                self.context_provider.activate(None)
        elif isinstance(active, Context):
            if stale_generation is not None:
                _set_runtime_identity_generation(active, stale_generation)
            self.context_provider.activate(None)

    def _recreate(
        self,
        trace_processors: Optional[list[TraceProcessor]] = None,
        compute_stats_enabled: Optional[bool] = None,
        apm_opt_out: Optional[bool] = None,
        appsec_enabled: Optional[bool] = None,
        llmobs_enabled: Optional[bool] = None,
        reset_buffer: bool = True,
        flush_writer: Optional[bool] = None,
        drop_buffered_traces: bool = False,
    ) -> None:
        """Re-initialize the tracer's processors and trace writer"""
        # Stop the writer.
        # This will stop the periodic thread in HTTPWriters, preventing memory leaks and unnecessary I/O.
        self._span_aggregator.reset(
            user_processors=trace_processors,
            compute_stats=compute_stats_enabled,
            apm_opt_out=apm_opt_out,
            appsec_enabled=appsec_enabled,
            llmobs_enabled=llmobs_enabled,
            reset_buffer=reset_buffer,
            flush_writer=flush_writer,
            drop_buffered_traces=drop_buffered_traces,
        )
        self._span_processors = _default_span_processors_factory(
            self._endpoint_call_counter_span_processor,
        )

    def start_span(
        self,
        name: str,
        child_of: Optional[Union[Span, Context]] = None,
        service: Optional[str] = None,
        resource: Optional[str] = None,
        span_type: Optional[str] = None,
        activate: bool = False,
        span_api: str = SPAN_API_DATADOG,
        attributes: Optional[Mapping[str, _AttributeValueType]] = None,
    ) -> Span:
        """Return a span that represents an operation called ``name``.

        Note that the :meth:`.trace` method will almost always be preferred
        over this method as it provides automatic span parenting. This method
        should only be used if manual parenting is desired.

        :param str name: the name of the operation being traced.
        :param object child_of: a ``Span`` or a ``Context`` instance representing the parent for this span.
        :param str service: the name of the service being traced.
        :param str resource: an optional name of the resource being tracked.
        :param str span_type: an optional operation type.
        :param activate: activate the span once it is created.
        :param attributes: span tags applied before activation and span start processors.

        To start a new root span::

            span = tracer.start_span("web.request")

        To create a child for a root span::

            root_span = tracer.start_span("web.request")
            span = tracer.start_span("web.decoder", child_of=root_span)

        Spans from ``start_span`` are not activated by default::

            with tracer.start_span("parent") as parent:
                assert tracer.current_span() is None
                with tracer.start_span("child", child_of=parent):
                    assert tracer.current_span() is None

            new_parent = tracer.start_span("new_parent", activate=True)
            assert tracer.current_span() is new_parent

        Note: be sure to finish all spans to avoid memory leaks and incorrect
        parenting of spans.
        """
        # PERF: avoid a helper call on the normal span-start path.
        post_fork_writer_pending = self._post_fork_writer_pending
        if post_fork_writer_pending:
            self._ensure_post_fork_writer()
        if self._new_process:
            self._new_process = False
            # The spans remaining in the context can not and will not be
            # finished in this new process. So to avoid memory leaks the
            # strong span reference (which will never be finished) is replaced
            # with a context representing the span.
            if isinstance(child_of, Span):
                new_ctx = child_of.context
                # If the child_of span was active then activate the new context
                # containing it so that the strong span referenced is removed
                # from the execution.
                if self.context_provider.active() is child_of:
                    self.context_provider.activate(new_ctx)
                child_of = new_ctx

        parent: Optional[Span] = None
        context: Optional[Context] = None
        trace_id: Optional[int] = None
        parent_id: Optional[int] = None

        if child_of is not None:
            # Both Context and Span expose trace_id/span_id; reading them off the
            # parent span (native) avoids materializing its Context here.
            trace_id = child_of.trace_id
            parent_id = child_of.span_id
            if isinstance(child_of, Context):
                context = child_of
            else:
                parent = child_of
                # PERF: reuse an existing context that already holds the shared
                # trace-level state instead of building one Context per span.
                context = child_of._context_for_child()

        # The following precedence is used for a new span's service:
        # 1. Explicitly provided service name
        #     a. User provided or integration provided service name
        # 2. Parent's service name (if defined)
        # 3. Globally configured service name
        #     a. `config.service`/`DD_SERVICE`/`DD_TAGS`
        service_source: str = ""
        if service is None:
            if parent:
                service = parent.service
                service_source = parent.get_tag(_SERVICE_SOURCE) or ""
            else:
                service = config.service
        else:
            if service in config._integration_default_services:
                service_source = service
            else:
                service_source = "m"

        # Update the service name based on any mapping
        if service is not None:
            service = config.service_mapping.get(service, service)

        links = context._span_links if not parent and context else []
        if trace_id or links or (context and context._baggage):
            # child_of a non-empty context, so either a local child span or from a remote context
            span = Span(
                name=name,
                context=context,
                trace_id=trace_id,
                parent_id=parent_id,
                service=service,
                resource=resource,
                span_type=span_type,
                span_api=span_api,
                links=links,
                on_finish=[self._on_span_finish],
            )

            # Extra attributes when from a local parent
            if parent:
                span._inherit_from_parent(parent)

            for k, v in _get_metas_to_propagate(context):
                # We do not want to propagate AppSec propagation headers
                # to children spans, only across distributed spans
                if k not in (SAMPLING_DECISION_TRACE_TAG_KEY, TRACE_SOURCE_PROPAGATION_KEY):
                    span._set_attribute(k, v)
        else:
            # this is the root span of a new trace
            span = Span(
                name=name,
                context=context,
                service=service,
                resource=resource,
                span_type=span_type,
                span_api=span_api,
                on_finish=[self._on_span_finish],
            )
            if config._report_hostname:
                span._set_attribute(_HOSTNAME_KEY, hostname.get_hostname())

        runtime_id = None
        identity = self._span_aggregator._runtime_identity
        if identity is not None:
            # MicroVM and SnapStart only. A refresh publishes the generation and runtime ID together, so reading them
            # once keeps a span's generation and runtime-id tag on the same writer without a lock.
            identity_generation, runtime_id = identity
            if parent is not None:
                parent_generation = parent._get_ctx_item(_RUNTIME_IDENTITY_GENERATION_KEY)
                if parent_generation is not None:
                    identity_generation = min(identity_generation, parent_generation)
            elif isinstance(child_of, Context):
                # A retained context may be used after a MicroVM refresh. Keep its old
                # generation so the span is rejected instead of joining the new runtime trace.
                parent_generation = _get_runtime_identity_generation(child_of)
                if parent_generation is not None:
                    identity_generation = min(identity_generation, parent_generation)
                else:
                    _set_runtime_identity_generation(child_of, identity_generation)
            span._set_ctx_item(_RUNTIME_IDENTITY_GENERATION_KEY, identity_generation)
            if not self._span_aggregator._identity_generation_is_current(identity_generation):
                # on_span_start() never runs for this span, so record its context here; otherwise
                # child_of=span.context would be treated as current and join the new runtime.
                _set_runtime_identity_generation(span.context, identity_generation)
                if activate:
                    self.context_provider.activate(span)
                return span

        if not span._parent:
            # Local root: continued when the parent is an extracted remote context, new otherwise.
            (_SEGMENT_CONTINUED if trace_id else _SEGMENT_NEW).add()
            span._set_attribute("runtime-id", runtime_id or get_runtime_id())
            span._set_attribute(PID, self._pid)

        # Apply default global tags.
        if self._tags:
            span.set_tags(self._tags)

        if service and service_source:
            span._set_attribute(_SERVICE_SOURCE, service_source)

        if config.env and not config._otel_trace_semantics_enabled:
            span._set_attribute(ENV_KEY, config.env)

        # Only set the version tag on internal spans.
        if config.version and not config._otel_trace_semantics_enabled:
            root_span = self.current_root_span()
            # if: 1. the span is the root span and the span's service matches the global config; or
            #     2. the span is not the root, but the root span's service matches the span's service
            #        and the root span has a version tag
            # then the span belongs to the user application and so set the version tag
            if (root_span is None and service == config.service) or (
                root_span and root_span.service == service and root_span.get_tag(VERSION_KEY) is not None
            ):
                span._set_attribute(VERSION_KEY, config.version)

        if attributes:
            original_service = span.service if parent is not None else None
            if span_api == SPAN_API_OTEL:
                # OTel numeric attributes must not trigger Datadog tag-setter controls.
                for key, value in attributes.items():
                    if isinstance(value, (int, float)):
                        span._set_attribute(key, value)
                    else:
                        span.set_tag(key, value)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            else:
                # Keep set_tags' legacy public annotation while accepting creation attributes.
                span.set_tags(attributes)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            if parent is not None and span.service != original_service:
                span._inherit_from_parent(parent)

        if activate:
            self.context_provider.activate(span)

        # Only call span processors if the tracer is enabled (even if APM opted out)
        if self.enabled or standalone_config.apm_opt_out or config._llmobs_enabled:
            for p in chain(self._span_processors, SpanProcessor.__processors__, [self._span_aggregator]):
                if p:
                    p.on_span_start(span)
        # A refresh can fail after this span observed the new generation, leaving the discarded writer
        # installed. Retry before returning the span so it cannot finish into the closed writer.
        if identity is not None and not post_fork_writer_pending and self._post_fork_writer_pending:
            self._ensure_post_fork_writer()
        core.dispatch("trace.span_start", (span,))
        return span

    _start_span = start_span

    def _start_span_after_shutdown(
        self,
        name: str,
        child_of: Optional[Union[Span, Context]] = None,
        service: Optional[str] = None,
        resource: Optional[str] = None,
        span_type: Optional[str] = None,
        activate: bool = False,
        span_api: str = SPAN_API_DATADOG,
        attributes: Optional[Mapping[str, _AttributeValueType]] = None,
    ) -> Span:
        span = self._start_span(
            name,
            child_of,
            service,
            resource,
            span_type,
            activate,
            span_api,
            attributes=attributes,
        )
        log.warning(
            "Spans started after the tracer has been shut down will not be sent to the Datadog Agent: %s.", span
        )
        return span

    def _on_span_finish(self, span: Span) -> None:
        # PERF: active() pops finished spans off the active context (via _update_active), so it must
        # run unconditionally. Skip current_span()'s extra isinstance check when debug logging is off.
        active = self.context_provider.active()
        identity_refresh_enabled = self._span_aggregator._runtime_identity is not None
        # A MicroVM identity refresh invalidates the old logical runtime before its
        # spans finish. Do not let those spans reach side-effecting finish hooks.
        if identity_refresh_enabled and not self._span_aggregator._is_span_identity_current(span):
            # The profiler still has to drop the thread attribution it keeps until the span finishes.
            core.dispatch("trace.span_discard", (span,))
            return
        if log.isEnabledFor(logging.DEBUG):
            # Debug check: if the finishing span has a parent and its parent
            # is not the next active span then this is an error in synchronous tracing.
            if span._parent is not None and active is not span._parent:
                log.debug(
                    "span %r closing after its parent %r, this is an error when not using async",
                    span,
                    span._parent,
                )

        # run handlers before flushing that don't need the span in its final state
        core.dispatch("trace.span_finish", (span,))

        integration_name = span._get_str_attribute(COMPONENT) or span._span_api
        existing_service_source = span._get_str_attribute(_SERVICE_SOURCE)
        if span.service in config._integration_default_services or (
            span.service == config._inferred_base_service and not config._is_user_provided_service
        ):
            if not existing_service_source or (
                existing_service_source
                and not existing_service_source.startswith("opt.")
                and integration_name != span._span_api
            ):
                span._set_attribute(_SERVICE_SOURCE, integration_name)

        # Only call span processors if the tracer is enabled (even if APM opted out)
        if self.enabled or standalone_config.apm_opt_out or config._llmobs_enabled:
            for p in chain(self._span_processors, SpanProcessor.__processors__, [self._span_aggregator]):
                if p:
                    p.on_span_finish(span)

        log.debug("finishing span - %r (enabled:%s)", span, self.enabled)
        if identity_refresh_enabled:
            # Send outside the aggregator lock so a sync send stuck in retries cannot block span starts or /run.
            self._span_aggregator._flush_pending_sync_write()

    def _log_compat(self, level, msg):
        """Logs a message for the given level.

        Instead, something like this will be printed to stderr:
            No handlers could be found for logger "ddtrace.tracer"

        Since the global tracer is configured on import and it is recommended
        to import the tracer as early as possible, it will likely be the case
        that there are no handlers installed yet.
        """
        log.log(level, msg)

    def trace(
        self,
        name: str,
        service: Optional[str] = None,
        resource: Optional[str] = None,
        span_type: Optional[str] = None,
        span_api: str = SPAN_API_DATADOG,
    ) -> Span:
        """Activate and return a new span that inherits from the current active span.

        :param str name: the name of the operation being traced
        :param str service: the name of the service being traced. If not set,
                            it will inherit the service from its parent.
        :param str resource: an optional name of the resource being tracked.
        :param str span_type: an optional operation type.

        The returned span *must* be ``finish``'d or it will remain in memory
        indefinitely::

            >>> span = tracer.trace("web.request")
                try:
                    # do something
                finally:
                    span.finish()

            >>> with tracer.trace("web.request") as span:
                    # do something

        Example of the automatic parenting::

            parent = tracer.trace("parent")     # has no parent span
            assert tracer.current_span() is parent

            child  = tracer.trace("child")
            assert child.parent_id == parent.span_id
            assert tracer.current_span() is child
            child.finish()

            # parent is now the active span again
            assert tracer.current_span() is parent
            parent.finish()

            assert tracer.current_span() is None

            parent2 = tracer.trace("parent2")
            assert parent2.parent_id is None
            parent2.finish()
        """
        return self.start_span(
            name,
            child_of=self.context_provider.active(),
            service=service,
            resource=resource,
            span_type=span_type,
            activate=True,
            span_api=span_api,
        )

    def current_root_span(self) -> Optional[Span]:
        """Returns the local root span of the current execution/process.

        Note: This cannot be used to access the true root span of the trace
        in a distributed tracing setup if the actual root span occurred in
        another execution/process.

        This is useful for attaching information to the local root span
        of the current execution/process, which is often also service
        entry span.

        For example::

            # get the local root span
            local_root_span = tracer.current_root_span()
            # set the host just once on the root span
            if local_root_span:
                local_root_span.set_tag('host', '127.0.0.1')
        """
        span = self.current_span()
        if span is None:
            return None
        return span._local_root

    def current_span(self) -> Optional[Span]:
        """Return the active span in the current execution context.

        Note that there may be an active span represented by a context object
        (like from a distributed trace) which will not be returned by this
        method.
        """
        active = self.context_provider.active()
        return active if isinstance(active, Span) else None

    @property
    def agent_trace_url(self) -> Optional[str]:
        """Trace agent url"""
        writer = self._span_aggregator.writer
        if isinstance(writer, AgentWriterInterface):
            # An agentless writer points at the trace intake, which is not an agent..
            if getattr(writer, "agentless", False):
                return None
            return writer.intake_url

        return None

    def flush(self):
        """Flush the buffer of the trace writer. This does nothing if an unbuffered trace writer is used."""
        self._ensure_post_fork_writer()
        self._span_aggregator.writer.flush_queue()

    def _wrap_generator(
        self,
        f: AnyCallable,
        span_name: str,
        service: Optional[str] = None,
        resource: Optional[str] = None,
        span_type: Optional[str] = None,
    ) -> AnyCallable:
        """Wrap a generator function with tracing."""

        @functools.wraps(f)
        def func_wrapper(*args, **kwargs):
            if self._wrap_executor is not None:
                return self._wrap_executor(
                    self,
                    f,
                    args,
                    kwargs,
                    span_name,
                    service=service,
                    resource=resource,
                    span_type=span_type,
                )

            with self.trace(span_name, service=service, resource=resource, span_type=span_type):
                return_value = yield from f(*args, **kwargs)
                return return_value

        return cast(AnyCallable, func_wrapper)

    def _wrap_generator_async(
        self,
        f: AnyCallable,
        span_name: str,
        service: Optional[str] = None,
        resource: Optional[str] = None,
        span_type: Optional[str] = None,
    ) -> AnyCallable:
        """Wrap an async generator function with tracing."""

        @functools.wraps(f)
        async def func_wrapper(*args, **kwargs):
            with self.trace(span_name, service=service, resource=resource, span_type=span_type):
                # Delegate to the wrapped async generator: forward sent values,
                # thrown exceptions, and close requests. This is required so that
                # `try/finally` cleanup inside the generator runs; otherwise, the wrapper
                # can fail when used with `contextlib.asynccontextmanager`.
                agen: AsyncGenerator[Any, Any] = f(*args, **kwargs)
                to_send: Any = None
                to_throw: Optional[BaseException] = None
                while True:
                    try:
                        item: Any = await (agen.athrow(to_throw) if to_throw is not None else agen.asend(to_send))
                    except StopAsyncIteration:
                        return
                    try:
                        to_send, to_throw = (yield item), None
                    except GeneratorExit:
                        await agen.aclose()
                        raise
                    except BaseException as exc:
                        to_throw = exc

        return cast(AnyCallable, func_wrapper)

    def wrap(
        self,
        name: Optional[str] = None,
        service: Optional[str] = None,
        resource: Optional[str] = None,
        span_type: Optional[str] = None,
    ) -> Callable[[AnyCallable], AnyCallable]:
        """
        A decorator used to trace an entire function. If the traced function
        is a coroutine, it traces the coroutine execution when is awaited.

        :param str name: the name of the operation being traced. If not set,
                         defaults to the fully qualified function name.
        :param str service: the name of the service being traced. If not set,
                            it will inherit the service from its parent.
        :param str resource: an optional name of the resource being tracked.
        :param str span_type: an optional operation type.

        >>> @tracer.wrap('my.wrapped.function', service='my.service')
            def run():
                return 'run'

        >>> # name will default to 'execute' if unset
            @tracer.wrap()
            def execute():
                return 'executed'

        >>> # or use it in asyncio coroutines
            @tracer.wrap()
            async def coroutine():
                return 'executed'

        >>> @tracer.wrap()
            @asyncio.coroutine
            def coroutine():
                return 'executed'

        >>> # or use it on generators
            @tracer.wrap()
            def gen():
                yield 'executed'

        >>> @tracer.wrap()
            async def gen():
                yield 'executed'

        You can access the current span using `tracer.current_span()` to set
        tags:

        >>> @tracer.wrap()
            def execute():
                span = tracer.current_span()
                span.set_tag('a', 'b')
        """

        def wrap_decorator(f: AnyCallable) -> AnyCallable:
            span_name = name if name else _default_wrap_span_name(f)

            # detect if the the given function is a coroutine and/or a generator
            # to use the right decorator; this initial check ensures that the
            # evaluation is done only once for each @tracer.wrap
            if inspect.isgeneratorfunction(f):
                func_wrapper = self._wrap_generator(
                    f,
                    span_name,
                    service=service,
                    resource=resource,
                    span_type=span_type,
                )
            elif inspect.isasyncgenfunction(f):
                func_wrapper = self._wrap_generator_async(
                    f,
                    span_name,
                    service=service,
                    resource=resource,
                    span_type=span_type,
                )
            elif iscoroutinefunction(f):
                # create an async wrapper that awaits the coroutine and traces it
                @functools.wraps(f)
                async def func_wrapper(*args, **kwargs):
                    with self.trace(span_name, service=service, resource=resource, span_type=span_type):
                        return await f(*args, **kwargs)

            else:

                @functools.wraps(f)
                def func_wrapper(*args, **kwargs):
                    # if a wrap executor has been configured, it is used instead
                    # of the default tracing function
                    if self._wrap_executor is not None:
                        return self._wrap_executor(
                            self,
                            f,
                            args,
                            kwargs,
                            span_name,
                            service=service,
                            resource=resource,
                            span_type=span_type,
                        )

                    # otherwise fallback to a default tracing
                    with self.trace(span_name, service=service, resource=resource, span_type=span_type):
                        return f(*args, **kwargs)

            core.dispatch("tracer.wrap", (unwrap(f),))

            return func_wrapper

        return wrap_decorator

    def set_tags(self, tags: dict[str, str]) -> None:
        """Set some tags at the tracer level.
        This will append those tags to each span created by the tracer.

        :param dict tags: dict of tags to set at tracer level
        """
        self._tags.update(tags)
        self._span_aggregator._set_resource_attributes(self._tags)

    def shutdown(self, timeout: Optional[float] = None) -> None:
        """Shutdown the tracer and flush finished traces. Avoid calling shutdown multiple times.

        :param timeout: How long in seconds to wait for the background worker to flush traces
            before exiting or :obj:`None` to block until flushing has successfully completed (default: :obj:`None`)
        :type timeout: :obj:`int` | :obj:`float` | :obj:`None`
        """
        if not self._shutdown_lock.acquire(blocking=False):
            # Already shutting down from this or another thread — skip re-entrant call
            return
        try:
            # With identity refresh (MicroVM or SnapStart), bound the wait by timeout: a refresh on another thread
            # can hold this lock while waiting for an aggregator or writer lock held by the thread an exit-signal
            # handler interrupted to run this. A refresh still in flight after the wait stops the writer it
            # installs once it sees the flag.
            # Lock.acquire() rejects negative timeouts other than -1, which shutdown() used to accept.
            wait = max(timeout, 0) if timeout is not None and supports_runtime_identity_refresh() else -1
            locked = self._post_fork_lock.acquire(timeout=wait)
            try:
                # Normally wait out an in-flight identity refresh (bounded in a MicroVM, see above) so the writer
                # it installs is the one stopped below, and make later refreshes skip building a writer that
                # nothing would stop.
                self._shutting_down = True
                # Do not recreate an inherited writer only to shut it down. The span aggregator
                # discards its buffered traces during shutdown.
                self._post_fork_writer_pending = False
            finally:
                if locked:
                    self._post_fork_lock.release()
            self._new_process = False
            for processor in chain(self._span_processors, SpanProcessor.__processors__, [self._span_aggregator]):
                if processor:
                    processor.shutdown(timeout)
            self.enabled = False
            self._wrap_executor = None
            self.context_provider.activate(None)
            if self.start_span != self._start_span_after_shutdown:
                # Ensure that tracer exit hooks are registered and unregistered once per instance
                forksafe.unregister_before_fork(self._sample_before_fork)
                atexit.unregister(self._atexit)
                forksafe.unregister(self._child_after_fork)
                self.start_span = self._start_span_after_shutdown  # type: ignore[method-assign]
        finally:
            self._shutdown_lock.release()

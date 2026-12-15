from collections.abc import Mapping
import json
import logging
import signal
import sys
from typing import Any
from typing import Callable
from typing import Optional
from typing import Union
from typing import cast

import ddtrace
from ddtrace import config
from ddtrace.internal import atexit
from ddtrace.internal import process_tags
from ddtrace.internal import service
from ddtrace.internal import uwsgi
from ddtrace.internal.datadog.profiling import ddup
from ddtrace.internal.datadog.profiling import gc_pause
from ddtrace.internal.forksafe import Lock
from ddtrace.internal.module import ModuleWatchdog
from ddtrace.internal.settings import env as _env
from ddtrace.internal.settings.profiling import config as profiling_config
from ddtrace.internal.settings.profiling import config_str
from ddtrace.internal.telemetry import telemetry_writer
from ddtrace.internal.telemetry.constants import TELEMETRY_APM_PRODUCT
from ddtrace.profiling import collector
from ddtrace.profiling import scheduler
from ddtrace.profiling.collector import exception
from ddtrace.profiling.collector import gc as gc_collector
from ddtrace.profiling.collector import memalloc
from ddtrace.profiling.collector import pytorch
from ddtrace.profiling.collector import stack
from ddtrace.profiling.collector import threading


LOG = logging.getLogger(__name__)

# CPython runs the multiprocessing resource tracker as
# python -c "from multiprocessing.resource_tracker import main;main(<fd>)".
_RESOURCE_TRACKER_COMMAND = "from multiprocessing.resource_tracker import main"


def _is_multiprocessing_resource_tracker() -> bool:
    # sys.orig_argv is only available on Python 3.10+.
    argv: list[str] = getattr(sys, "orig_argv", [])
    return any(_RESOURCE_TRACKER_COMMAND in arg for arg in argv)


class Profiler:
    """Run profiling while code is executed.

    Note that the whole Python process is profiled, not only the code executed. Data from all running threads are
    caught.

    """

    _active_instance: Optional["Profiler"] = None
    _active_lock = Lock()

    # The SIGTERM and SIGINT handlers in place after we last registered.
    _exit_signal_handler: Optional[tuple[Any, Any]] = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._profiler: _ProfilerInstance = _ProfilerInstance(*args, **kwargs)

    def start(self) -> None:
        """Start the profiler."""
        with Profiler._active_lock:
            active = Profiler._active_instance
            if active is not None and active is not self and active._profiler.status == service.ServiceStatus.RUNNING:
                LOG.error(
                    "[profiling] A profiler is already running. Only one profiler instance can be active at a time. "
                    "The second profiler will not be started."
                )
                return

            if _is_multiprocessing_resource_tracker():
                # The tracker only runs CPython's cleanup loop, so there is nothing to profile.
                LOG.debug("[profiling] Not starting the profiler in the multiprocessing resource tracker")
                return

            try:
                uwsgi.check_uwsgi(self._start_on_fork, atexit=self.stop)
            except uwsgi.uWSGIMasterProcess:
                # Do nothing in master, the profiler will be started in each worker via _start_on_fork
                return
            except uwsgi.uWSGIConfigDeprecationWarning:
                LOG.warning("uWSGI configuration deprecation warning", exc_info=True)
                # Turn off profiling in this case, this is mostly for
                # uwsgi<2.0.30 when --skip-atexit is not set with --lazy-apps
                # or --lazy. See uwsgi.check_uwsgi() for details.
                return

            self._profiler.start()
            Profiler._active_instance = self

        atexit.register(self.stop)

        Profiler._register_exit_signal_handler()

        # Note: For regular fork(), native pthread_atfork handlers restart the sampling thread
        # and PeriodicThread auto-restart handles the Scheduler. No explicit forksafe hook needed.
        # For uWSGI, _start_on_fork is registered via uwsgidecorators.postfork() in check_uwsgi().

        telemetry_writer.product_activated(TELEMETRY_APM_PRODUCT.PROFILER, True)

    def stop(self, flush: bool = True) -> None:
        """Stop the profiler.

        :param flush: Flush last profile.
        """
        atexit.unregister(self.stop)
        try:
            with Profiler._active_lock:
                self._profiler.stop(flush)
                if Profiler._active_instance is self:
                    Profiler._active_instance = None
            telemetry_writer.product_activated(TELEMETRY_APM_PRODUCT.PROFILER, False)
        except service.ServiceStatusError:
            # Not a best practice, but for backward API compatibility that allowed to call `stop` multiple times.
            pass

    @staticmethod
    def _register_exit_signal_handler() -> None:
        """Make SIGTERM and SIGINT flush and stop the active profiler."""
        # Register again if application code has replaced the SIGTERM or SIGINT handler
        # since the last registration. If it chained on top of ours, our handler will run twice,
        # which is harmless because the second call will find no active instance.
        if Profiler._exit_signal_handler is not None and Profiler._exit_signal_handler == (
            signal.getsignal(signal.SIGTERM),
            signal.getsignal(signal.SIGINT),
        ):
            return

        Profiler._exit_signal_handler = atexit.register_on_exit_signal(Profiler._stop_active_instance_on_signal)

    @staticmethod
    def _stop_active_instance_on_signal() -> None:
        """Flush and stop whichever profiler is active when an exit signal arrives."""
        active = Profiler._active_instance
        if active is not None:
            active._stop_on_signal()

    def _stop_on_signal(self) -> None:
        """Flush and stop the profiler when an exit signal (SIGTERM/SIGINT) is received.

        Signal handlers run in the main thread between bytecodes. If the main thread already
        holds _active_lock (e.g. SIGTERM races with start or stop), a blocking acquire
        would deadlock. We use non-blocking acquire and bail out when the lock is unavailable:
        in that case start/stop is already in progress and will handle cleanup itself.

        This mirrors the pattern used by the tracer's shutdown method.
        """
        atexit.unregister(self.stop)

        if not Profiler._active_lock.acquire(blocking=False):
            # If the lock is unavailable, stop is already running on the main thread
            # (signal handlers are delivered between bytecodes of the main thread, so the main
            # thread itself holds the lock). A blocking acquire here would deadlock. We bail out
            # and rely on the in-progress stop to complete the flush. The narrow race where
            # _raise_default terminates the process before stop finishes is a known
            # limitation: there is no safe way to wait for a lock held by the
            # current thread from within a signal handler.
            return

        try:
            self._profiler._in_signal_handler = True
            self._profiler.stop(flush=True)
        except service.ServiceStatusError:
            pass
        except Exception:
            LOG.debug("[profiling] Exception while stopping profiler on exit signal", exc_info=True)
        finally:
            self._profiler._in_signal_handler = False
            if Profiler._active_instance is self:
                Profiler._active_instance = None
            telemetry_writer.product_activated(TELEMETRY_APM_PRODUCT.PROFILER, False)
            Profiler._active_lock.release()

    def _start_on_fork(self) -> None:
        """Start a fresh profiler in child process after fork. This is needed for uWSGI support."""
        with Profiler._active_lock:
            if Profiler._active_instance is not None:
                LOG.error(
                    "[profiling] A profiler is already running. Only one profiler instance can be active at a time. "
                    "The second profiler will not be started."
                )
                return

            self._profiler.start()
            Profiler._active_instance = self

        # start() returned before reporting activation in the uWSGI master, so the worker reports it.
        telemetry_writer.product_activated(TELEMETRY_APM_PRODUCT.PROFILER, True)

    def __getattr__(self, key: str) -> Any:
        # Without this, any lookup on an instance that skipped __init__ (e.g. copy.copy, pickle) recurses forever.
        if key == "_profiler":
            raise AttributeError(key)
        return getattr(self._profiler, key)


class _ProfilerInstance(service.Service):
    """An instance of the profiler.

    Each process must manage its own instance.

    """

    def __init__(
        self,
        service: Optional[str] = None,
        tags: Optional[dict[str, str]] = None,
        env: Optional[str] = None,
        version: Optional[str] = None,
        tracer: Any = ddtrace.tracer,
        api_key: Optional[str] = None,
        _memory_collector_enabled: Optional[bool] = None,
        _stack_collector_enabled: Optional[bool] = None,
        _lock_collector_enabled: Optional[bool] = None,
        _pytorch_collector_enabled: Optional[bool] = None,
        _exception_profiling_enabled: Optional[bool] = None,
        enable_code_provenance: Optional[bool] = None,
        endpoint_collection_enabled: Optional[bool] = None,
        _gc_collector_enabled: Optional[bool] = None,
    ) -> None:
        super().__init__()
        # User-supplied values
        self.service: Optional[str] = service if service is not None else config.service
        self.tags: dict[str, str] = dict(tags if tags is not None else profiling_config.tags)
        self.env: Optional[str] = env if env is not None else config.env
        self.version: Optional[str] = version if version is not None else config.version
        self.tracer: Any = tracer
        self.api_key: Optional[str] = api_key if api_key is not None else config._dd_api_key

        self._memory_collector_enabled: bool = (
            _memory_collector_enabled if _memory_collector_enabled is not None else profiling_config.memory.enabled
        )
        self._stack_collector_enabled: bool = (
            _stack_collector_enabled if _stack_collector_enabled is not None else profiling_config.stack.enabled
        )
        self._lock_collector_enabled: bool = (
            _lock_collector_enabled if _lock_collector_enabled is not None else profiling_config.lock.enabled
        )
        self._gc_collector_enabled: bool = (
            _gc_collector_enabled if _gc_collector_enabled is not None else profiling_config.gc_time.enabled
        )
        self._pytorch_collector_enabled: bool = (
            _pytorch_collector_enabled if _pytorch_collector_enabled is not None else profiling_config.pytorch.enabled
        )
        self._exception_profiling_enabled: bool = (
            _exception_profiling_enabled
            if _exception_profiling_enabled is not None
            else profiling_config.exception.enabled
        )
        self.enable_code_provenance: bool = (
            enable_code_provenance if enable_code_provenance is not None else profiling_config.code_provenance
        )
        self.endpoint_collection_enabled: bool = (
            endpoint_collection_enabled
            if endpoint_collection_enabled is not None
            else profiling_config.endpoint_collection
        )

        # Non-user-supplied values
        # Note: memalloc.MemoryCollector is not a subclass of collector.Collector, so we need to use a union type.
        #       This is because its snapshot method cannot be static.
        self._collectors: list[collector.Collector | memalloc.MemoryCollector] = []
        self._collectors_on_import: Optional[list[tuple[str, Callable[[Any], None]]]] = None
        self._collectors_on_import_armed: list[tuple[str, Callable[[Any], None]]] = []
        self._scheduler: Optional[Union[scheduler.Scheduler, scheduler.ServerlessScheduler]] = None
        self._in_signal_handler: bool = False
        self._lambda_function_name: Optional[str] = _env.get("AWS_LAMBDA_FUNCTION_NAME")

        self.process_tags: Optional[str] = process_tags.process_tags or None

        self.__post_init__()

    def __eq__(self, other: Any) -> bool:
        for k, v in vars(self).items():
            if k.startswith("_") or k in self._COPY_IGNORE_ATTRIBUTES:
                continue
            if v != getattr(other, k, None):
                return False
        return True

    def _start_exporter(self) -> None:
        if self._lambda_function_name is not None:
            self.tags.update({"functionname": self._lambda_function_name})

        # Build the list of enabled Profiling features and send along as a tag.
        # Reflect this instance's GC choice: remote all-off can suppress bootstrap GC
        # without clearing the env opt-in that config_str reads. Registration may
        # still strip gctime below after ddup.config().
        profiler_config: str = config_str(profiling_config)
        if not self._gc_collector_enabled:
            features: list[str] = [f for f in profiler_config.split("_") if f != "gctime"]
            profiler_config = "_".join(features)
        self.tags.update({"profiler_config": profiler_config})

        if self.endpoint_collection_enabled:
            self.tracer._endpoint_call_counter_span_processor.enable()

        def _apply_ddup_config() -> None:
            # Configure the exporter from self.tags. Called again after a rejected
            # GC registration rewrites profiler_config so the published tag matches.
            ddup.config(
                env=self.env,
                service=self.service,
                version=self.version,
                tags=cast(Mapping[Union[str, bytes], Union[str, bytes]], self.tags),
                max_nframes=profiling_config.max_frames,
                timeline_enabled=profiling_config.timeline_enabled,
                output_filename=profiling_config.output_pprof,
                sample_pool_capacity=profiling_config.sample_pool_capacity,
                timeout=profiling_config.api_timeout_ms,
                process_tags=self.process_tags,
            )

        # Configure before mutating the process-wide sample mask so a failed setup
        # does not leave GC columns enabled for a later non-GC start — except when the
        # env still opts into GC Time. Remote all-off can suppress this instance's
        # collector while another collector (e.g. PyTorch) still starts the exporter;
        # reserve GC columns then so a later resume is not rejected after schema fix.
        _apply_ddup_config()
        reserve_gc_sample_types: bool = gc_pause.is_available and (
            self._gc_collector_enabled or bool(profiling_config.gc_time.enabled)
        )
        if reserve_gc_sample_types:
            # Profile columns are fixed on the first ddup.start(). A later profiler
            # that turns GC on after a non-GC start cannot add gc-time columns; skip
            # the collector so the tracker does not drain pauses that never export.
            gc_sample_types_ready: bool = ddup.config_sample_type(ddup.SAMPLE_TYPE_GC)
            if self._gc_collector_enabled and not gc_sample_types_ready:
                LOG.warning(
                    "[profiling] GC Time sample types were rejected after the exporter "
                    "schema was fixed; disabling the GC collector for this profiler"
                )
                self._gc_collector_enabled = False
                self._collectors = [col for col in self._collectors if not isinstance(col, gc_collector.GCCollector)]
                # ddup.config() already published the provisional gctime tag; rewrite
                # it so uploads match the settings channel below.
                stripped_features: list[str] = [f for f in profiler_config.split("_") if f != "gctime"]
                profiler_config = "_".join(stripped_features)
                self.tags["profiler_config"] = profiler_config
                _apply_ddup_config()
        ddup.start()

        # Surface the effective profiler configuration on each uploaded profile
        # under the event's `info.profiler.settings` header. This is a one-shot
        # snapshot at startup; runtime-mutable values (e.g. the adaptive
        # sampling interval) are already exposed via ProfilerStats fields.
        try:
            settings: dict[str, Any] = profiling_config.dump_settings()
            # Drop `tags`: user/process tags already ride on the upload event's
            # dedicated tag channel and would otherwise be duplicated into
            # `info.profiler.settings.tags.*` for no extra signal.
            settings.pop("tags", None)
            # Match profiler_config: remote suppress / rejected registration can
            # leave the env opt-in true while this instance has no GC collector.
            if not self._gc_collector_enabled:
                settings["gc_time.enabled"] = False
            info_payload: dict[str, Any] = {"profiler": {"settings": settings}}
            ddup.set_profiler_settings_json(json.dumps(info_payload))
        except Exception:
            LOG.debug("[profiling] Failed to publish profiler settings to info channel", exc_info=True)

    def __post_init__(self) -> None:
        if self._exception_profiling_enabled:
            LOG.debug("[profiling] Profiling ExceptionCollector enabled")
            try:
                self._collectors.append(exception.ExceptionCollector())
                LOG.debug("[profiling] Profiling ExceptionCollector initialized")
            except Exception:
                LOG.error("[profiling] Failed to start ExceptionCollector, disabling.", exc_info=True)

        if self._gc_collector_enabled and not gc_pause.is_available:
            LOG.debug("[profiling] GCCollector unavailable: %s", gc_pause.failure_msg)
            self._gc_collector_enabled = False

        if self._gc_collector_enabled:
            LOG.debug("[profiling] Profiling GCCollector enabled")
            try:
                self._collectors.append(gc_collector.GCCollector())
                LOG.debug("[profiling] Profiling GCCollector initialized")
            except Exception:
                LOG.error("[profiling] Failed to start GCCollector, disabling.", exc_info=True)

        if self._stack_collector_enabled:
            LOG.debug("[profiling] Profiling StackCollector enabled")
            try:
                self._collectors.append(stack.StackCollector(tracer=self.tracer))
                LOG.debug("[profiling] Profiling StackCollector initialized")
            except Exception:
                LOG.error("[profiling] Failed to start StackCollector, disabling.", exc_info=True)

        if self._lock_collector_enabled:
            # These collectors require the import of modules, so we create them
            # if their import is detected at runtime.
            def start_collector(collector_class: type[collector.Collector], **kwargs: Any) -> None:
                with self._service_lock:
                    if any(type(c) is collector_class for c in self._collectors):
                        return
                    col = collector_class(tracer=self.tracer, **kwargs)

                    if self.status == service.ServiceStatus.RUNNING:
                        # The profiler is already running so we need to start the collector
                        try:
                            col.start()
                            LOG.debug("[profiling] Started collector %r", col)
                        except collector.CollectorUnavailable:
                            LOG.debug("[profiling] Collector %r is unavailable, disabling", col)
                            self._rollback_collector_start(col)
                            return
                        except Exception:
                            LOG.error("[profiling] Failed to start collector %r, disabling.", col, exc_info=True)
                            self._rollback_collector_start(col)
                            return

                    self._collectors.append(col)

            def start_asyncio_collector(collector_name: str) -> None:
                # The asyncio collector module imports asyncio, which must not be loaded before the application
                # imports it.
                from ddtrace.profiling.collector import asyncio

                start_collector(getattr(asyncio, collector_name))

            self._collectors_on_import = [
                ("threading", lambda m: start_collector(threading.ThreadingLockCollector, module=m)),
                ("threading", lambda m: start_collector(threading.ThreadingRLockCollector, module=m)),
                ("threading", lambda m: start_collector(threading.ThreadingSemaphoreCollector, module=m)),
                ("threading", lambda m: start_collector(threading.ThreadingBoundedSemaphoreCollector, module=m)),
                ("threading", lambda m: start_collector(threading.ThreadingConditionCollector, module=m)),
                ("asyncio", lambda _: start_asyncio_collector("AsyncioLockCollector")),
                ("asyncio", lambda _: start_asyncio_collector("AsyncioSemaphoreCollector")),
                ("asyncio", lambda _: start_asyncio_collector("AsyncioBoundedSemaphoreCollector")),
                ("asyncio", lambda _: start_asyncio_collector("AsyncioConditionCollector")),
            ]

        if self._pytorch_collector_enabled:

            def start_pytorch_collector(collector_class: type[collector.Collector]) -> None:
                with self._service_lock:
                    if any(type(c) is collector_class for c in self._collectors):
                        return
                    col = collector_class()

                    if self.status == service.ServiceStatus.RUNNING:
                        # The profiler is already running so we need to start the collector
                        try:
                            col.start()
                            LOG.debug("[profiling] Started pytorch collector %r", col)
                        except collector.CollectorUnavailable:
                            LOG.debug("[profiling] Collector %r is unavailable, disabling", col)
                            self._rollback_collector_start(col)
                            return
                        except Exception:
                            LOG.error(
                                "[profiling] Failed to start collector %r pytorch, disabling.", col, exc_info=True
                            )
                            self._rollback_collector_start(col)
                            return

                    self._collectors.append(col)

            if self._collectors_on_import is None:
                self._collectors_on_import = []

            torch_hooks: list[tuple[str, Callable[[Any], None]]] = [
                ("torch", lambda _: start_pytorch_collector(pytorch.TorchProfilerCollector)),
            ]
            self._collectors_on_import.extend(torch_hooks)

        # _memory_collector_enabled keeps the requested value, which remote config compares with the one it wants.
        if self._memory_collector_enabled:
            if profiling_config.heap.sample_size > 0:
                self._collectors.append(memalloc.MemoryCollector())
            else:
                LOG.debug("[profiling] heap sample size is 0, not starting the memory collector")

        scheduler_class: type[Union[scheduler.Scheduler, scheduler.ServerlessScheduler]] = (
            scheduler.ServerlessScheduler if self._lambda_function_name else scheduler.Scheduler
        )

        self._scheduler = scheduler_class(
            before_flush=self._collectors_snapshot,
            tracer=self.tracer,
        )

    def _register_collectors_on_import(self) -> None:
        if self._collectors_on_import is None or self._collectors_on_import_armed:
            return

        if self.status != service.ServiceStatus.RUNNING:
            return

        # Bound to the attribute before arming, so that a raise here still leaves the
        # hooks that did go on recorded for the stop to take back off.
        for module, hook in self._collectors_on_import:
            try:
                ModuleWatchdog.register_module_hook(module, hook)
            except Exception:
                # register_module_hook adds the hook before running it, so it is still
                # registered after a failure. Take it back off to avoid raising an exception
                # if the module is imported again later.
                ModuleWatchdog.unregister_module_hook(module, hook)
                LOG.error(
                    "[profiling] Failed to watch for module %r to collect from, disabling.", module, exc_info=True
                )
            else:
                self._collectors_on_import_armed.append((module, hook))

    def _unregister_collectors_on_import(self) -> None:
        for module, hook in self._collectors_on_import_armed:
            ModuleWatchdog.unregister_module_hook(module, hook)

        self._collectors_on_import_armed = []

    def start(self, *args: Any, **kwargs: Any) -> None:
        super().start(*args, **kwargs)

        # This needs to be called here because it acquires _service_lock,
        # which Service.start holds for the whole of _start_service.
        self._register_collectors_on_import()

    def _collectors_snapshot(self) -> None:
        for c in self._collectors:
            try:
                c.snapshot()
            except Exception:
                LOG.error("[profiling] Error while snapshotting collector %r", c, exc_info=True)

    _COPY_IGNORE_ATTRIBUTES = {"status", "process_tags"}
    # Constructor arguments that are stored under a private name, so the generic filter below would drop them.
    _COPY_PRIVATE_ATTRIBUTES = (
        "_memory_collector_enabled",
        "_stack_collector_enabled",
        "_lock_collector_enabled",
        "_gc_collector_enabled",
        "_pytorch_collector_enabled",
        "_exception_profiling_enabled",
    )

    def copy(self) -> "_ProfilerInstance":
        kwargs = {
            key: value
            for key, value in vars(self).items()
            if not key.startswith("_") and key not in self._COPY_IGNORE_ATTRIBUTES
        }
        kwargs.update({key: getattr(self, key) for key in self._COPY_PRIVATE_ATTRIBUTES})
        return self.__class__(**kwargs)

    def _arm_native_heap_profiling(self) -> None:
        # See DD_PROFILING_NATIVE_HEAP_ENABLED. install() is permanent; children
        # inherit the patched GOT (and the activator skips a redundant re-install).
        # libdatadog may still refuse the patch via DD_HEAP_SAMPLING_ENABLED
        # (unset = on); that is not a ddtrace setting — see heap_gotter docs.
        if not profiling_config.native_heap.enabled:
            return

        from ddtrace.internal.datadog.profiling import heap_gotter

        try:
            if heap_gotter.install():
                mode: str = "live-heap" if heap_gotter.live_heap_enabled() else "allocation-only"
                LOG.info("Native heap profiling armed (GOT overrides installed, %s)", mode)
            else:
                LOG.warning("Native heap profiling requested but GOT overrides were not installed")
        except Exception:
            LOG.error("[profiling] Failed to arm native heap profiling", exc_info=True)

    def _start_collectors(self) -> None:
        started_collectors: list[collector.Collector | memalloc.MemoryCollector] = []
        for col in self._collectors:
            # A collector whose stop failed during a previous shutdown stays RUNNING. Retry its
            # cleanup so it can be started again instead of being dropped.
            if col.status != service.ServiceStatus.STOPPED:
                self._rollback_collector_start(col)

            try:
                col.start()
            except collector.CollectorUnavailable:
                LOG.debug("[profiling] Collector %r is unavailable, disabling", col)
                self._rollback_collector_start(col)
            except Exception:
                LOG.error("[profiling] Failed to start collector %r, disabling.", col, exc_info=True)
                self._rollback_collector_start(col)
            else:
                started_collectors.append(col)

        self._collectors = started_collectors

    @staticmethod
    def _rollback_collector_start(col: Union[collector.Collector, memalloc.MemoryCollector]) -> None:
        try:
            col._rollback_start()
        except Exception:
            LOG.debug("[profiling] Failed to clean up partially started collector %r", col, exc_info=True)

    def _rollback_start_service(self) -> None:
        # Best effort: Service.start leaves the status STOPPED when _start_service raises, so
        # stop() would refuse to run and anything started so far would keep running.
        if self._scheduler is not None:
            try:
                self._scheduler._rollback_start()
            except Exception:
                LOG.debug("[profiling] Failed to clean up partially started scheduler", exc_info=True)

        for col in reversed(self._collectors):
            if col.status != service.ServiceStatus.STOPPED:
                self._rollback_collector_start(col)

        self._disable_endpoint_collection()

    def _disable_endpoint_collection(self) -> None:
        if not self.endpoint_collection_enabled:
            return

        try:
            self.tracer._endpoint_call_counter_span_processor.disable()
        except Exception:
            LOG.debug("[profiling] Failed to disable endpoint collection", exc_info=True)

    def _start_service(self) -> None:
        """Start the profiler."""

        # Discard any pending telemetry counters left by a previous profiler
        # instance that stopped without flushing (e.g. signal-driven shutdown,
        # flush=False, or collectors that recorded events after the discard).
        try:
            from ddtrace.profiling.telemetry import discard_pending_telemetry

            discard_pending_telemetry()
        except Exception:
            LOG.debug("[profiling] Failed to discard pending telemetry on start", exc_info=True)

        self._arm_native_heap_profiling()

        try:
            # Start ddup
            self._start_exporter()

            # Start collectors (stack, memory, etc.)
            self._start_collectors()

            # Start the upload scheduler
            if self._scheduler is not None:
                self._scheduler.start()
        except BaseException:
            self._rollback_start_service()
            raise

    def _stop_service(self, flush: bool = True, join: bool = True) -> None:
        """Stop the profiler.

        :param flush: Flush a last profile.
        """
        LOG.debug("[profiling] Stopping profiler")

        # Prevent doing more initialisation now that we are shutting down.
        self._unregister_collectors_on_import()

        if self._scheduler is not None:
            scheduler_stopped: bool = True
            try:
                self._scheduler.stop()
            except service.ServiceStatusError:
                pass
            except Exception:
                scheduler_stopped = False
                LOG.error("Error while stopping the profile scheduler", exc_info=True)

            # Wait for the export to be over: export might need collectors (e.g., for snapshot) so we can't stop
            # collectors before the possibly running flush is finished.
            # If stop failed, the worker may never be signaled, so joining it without a timeout could hang forever.
            if join and scheduler_stopped:
                try:
                    self._scheduler.join()
                except Exception:
                    LOG.error("Error while joining the profile scheduler", exc_info=True)

            if flush:
                # Do not stop the collectors before flushing, they might be needed (snapshot)
                try:
                    # Skip telemetry emission when stopping from a signal handler to avoid
                    # deadlocking on the telemetry writer's metric-registration lock.
                    self._scheduler.flush(emit_telemetry=(not self._in_signal_handler))
                except Exception:
                    LOG.error("Error while flushing the last profile", exc_info=True)

        # Reset endpoint counter to prevent it from growing forever
        self._disable_endpoint_collection()

        for col in reversed(self._collectors):
            try:
                col.stop()
            except service.ServiceStatusError:
                # It's possible some collector failed to start, ignore failure to stop
                pass
            except Exception:
                LOG.error("Error while stopping collector %r", col, exc_info=True)

        if join:
            for col in reversed(self._collectors):
                try:
                    col.join()
                except Exception:
                    LOG.error("Error while joining collector %r", col, exc_info=True)

from __future__ import annotations

from functools import partial
import importlib
import signal
import sys
from types import ModuleType
from typing import TYPE_CHECKING
from typing import Any
from typing import Optional

from ddtrace.internal import atexit
from ddtrace.internal import forksafe
from ddtrace.internal import uwsgi
from ddtrace.internal.logger import get_logger
from ddtrace.internal.module import ModuleWatchdog
from ddtrace.internal.service import ServiceStatusError
from ddtrace.internal.settings._config import config
from ddtrace.internal.telemetry import telemetry_writer
from ddtrace.internal.threads import is_main_thread


if TYPE_CHECKING:
    from .processor import DataStreamsProcessor

log = get_logger(__name__)

required_module_to_integration = {
    "confluent_kafka": "kafka",
    "botocore": "botocore",
    "kombu": "kombu",
    "aiokafka": "aiokafka",
    "google.cloud.pubsub_v1": "google_cloud_pubsub",
    "aio_pika": "rabbitmq",
}
_processor: Optional[DataStreamsProcessor] = None
# Serializes processor creation and RC stop, so neither orphans a running processor.
# Fork-safe: a child must not inherit a lock held by a parent thread.
_processor_lock = forksafe.Lock()
# Set once the import hooks are registered; startup and remote config both register.
_integration_hooks_registered = False
# SIGTERM and SIGINT handlers in place after DSM last registered its exit-signal handler.
_exit_signal_handlers: Optional[tuple[Any, Any]] = None


def _on_exit_signal() -> None:
    """Shut down and flush the processor on SIGTERM/SIGINT, also when dormant."""
    processor = _processor
    # Same shutdown as at exit. A chained second call sends at most what was recorded since the first;
    # _atexit ignores the stopped service.
    if processor is not None:
        processor._atexit_func()


def _register_exit_signal_handler() -> None:
    """Register _on_exit_signal on the main thread, again only if the app replaced the handlers."""
    global _exit_signal_handlers
    # Signal handlers can only be installed on the main thread; elsewhere this is a no-op.
    if not is_main_thread():
        return
    if _exit_signal_handlers is not None and _exit_signal_handlers == (
        signal.getsignal(signal.SIGTERM),
        signal.getsignal(signal.SIGINT),
    ):
        return
    _exit_signal_handlers = atexit.register_on_exit_signal(_on_exit_signal)


def _on_messaging_client_imported(integration: str, module: ModuleType) -> None:
    """Load the DSM hook module of an imported messaging client. Never raises into the import."""
    try:
        importlib.import_module("ddtrace.internal.datastreams.%s" % integration)
    except Exception:  # noqa: BLE001 - an incompatible client must not break the application import
        log.debug("failed to load data streams hook module for %s", module.__name__, exc_info=True)


def _register_integration_hooks() -> None:
    """Load each messaging client's DSM hook module when the application imports the client.

    Clients already imported get their hook module now. Never imports a client,
    so it is safe on the remote config worker thread.
    """
    global _integration_hooks_registered
    # No lock: a racing duplicate registration only repeats an idempotent module import.
    if _integration_hooks_registered:
        return
    _integration_hooks_registered = True
    for integrated_library, integration in required_module_to_integration.items():
        ModuleWatchdog.register_module_hook(integrated_library, partial(_on_messaging_client_imported, integration))


def _register_http_listeners() -> None:
    from . import http

    http.register(data_streams_processor)


def _unregister_http_listeners() -> None:
    http = sys.modules.get(__name__ + ".http")
    if http is not None:
        http.unregister()


def _create_processor() -> DataStreamsProcessor:
    """Create, and so start, a processor. Callers hold _processor_lock or run at import.

    Callers then call _register_exit_signal_handler outside the lock.
    """
    # Imported here so that processes without data streams monitoring do not load the
    # processor and its dependencies (startup cost).
    from . import processor

    return processor.DataStreamsProcessor()


def _create_processor_in_worker() -> None:
    global _processor

    try:
        created = False
        with _processor_lock:
            # Recheck: remote config may have created the processor, or disabled DSM, first.
            if config._data_streams_enabled and _processor is None:
                _processor = _create_processor()
                created = True
        if created:
            _register_exit_signal_handler()
    finally:
        forksafe.unregister(_create_processor_in_worker)


def data_streams_processor(reset: bool = False) -> Optional[DataStreamsProcessor]:
    """Return the data streams processor, which exists when data streams monitoring is enabled.

    reset creates a new processor, e.g. for tests that enable data streams monitoring at runtime.
    """
    global _processor
    if reset and config._data_streams_enabled:
        with _processor_lock:
            replaced, _processor = _processor, _create_processor()
        # Covers a main-thread reset after the app replaced the handlers.
        _register_exit_signal_handler()
        if replaced is not None:
            # Do not leave the replaced processor running.
            try:
                replaced.shutdown(timeout=5)
            except ServiceStatusError:
                # Already shut down, e.g. by a test that owned it.
                pass
    # Hot path: one config lookup per hook dispatch. The processor left dormant by a
    # remote-config disable must not record: the handlers treat None as inactive.
    if not config._data_streams_enabled:
        return None
    return _processor


def _report_product_activated(status: bool) -> None:
    """Report the RC-toggled DSM state to telemetry. Never raises."""
    try:
        # Same name the product manager reports for the data-streams product.
        telemetry_writer.product_activated("data_streams", status)
    except Exception:  # noqa: BLE001 - never raise into the RC callback
        log.debug("failed to report data streams monitoring state to telemetry", exc_info=True)


def start_data_streams_processor() -> None:
    """Enable classic DSM at runtime from remote config. Never raises.

    Registers the hook-module import hooks skipped at startup when DSM was off,
    then creates the processor, or wakes the dormant one left by an earlier disable.
    """
    global _processor
    try:
        _register_integration_hooks()
    except Exception:  # noqa: BLE001 - DSM stays on; already loaded hook modules still record
        log.debug("failed to register data streams hook modules at runtime", exc_info=True)
    try:
        # On the remote config worker, a ddtrace thread: application threads never create the processor.
        created = False
        with _processor_lock:
            # Recheck: a racing disable may have landed while waiting for the lock.
            if config._data_streams_enabled and _processor is None:
                _processor = _create_processor()
                created = True
        if created:
            _register_exit_signal_handler()
        processor = data_streams_processor()
        if processor is not None:
            processor.wake()
            _register_http_listeners()
            _report_product_activated(True)
    except Exception:  # noqa: BLE001 - never raise into the RC callback
        log.debug("failed to enable data streams monitoring at runtime", exc_info=True)


def stop_data_streams_processor() -> None:
    """Disable classic DSM at runtime from remote config. Never raises.

    Flushes pending stats once and leaves the processor dormant, so a re-enable
    reuses it and its context variable. The flush retries, so this can block
    the remote config worker thread for a few seconds.
    """
    try:
        # Read under the lock so a processor being constructed is not missed;
        # flush outside it since the flush blocks.
        with _processor_lock:
            processor = _processor
        _report_product_activated(False)
        _unregister_http_listeners()
        if processor is not None:
            processor.go_dormant()
    except Exception:  # noqa: BLE001 - never raise into the RC callback
        log.debug("failed to disable data streams monitoring at runtime", exc_info=True)


if config._data_streams_enabled:
    # Create, and so start, the processor when ddtrace is imported, rather than on the first
    # checkpoint: an application thread must not start ddtrace threads, as it might be holding
    # locks of its own.
    if uwsgi.will_fork_without_fork_hooks():
        # A worker forked while a thread of the master holds the GIL hangs. Create the processor
        # in each worker instead, from the fork hooks that uwsgi runs after the fork.
        forksafe.register(_create_processor_in_worker)
    else:
        _processor = _create_processor()
        _register_exit_signal_handler()
    _register_http_listeners()
    # Last: a client imported before ddtrace runs its hook immediately, against this fully initialized package.
    _register_integration_hooks()

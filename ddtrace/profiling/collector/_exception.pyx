import _thread
import logging
import sysconfig as _sysconfig
import sys
import threading
import time
from typing import Optional

from libc.stdint cimport uint64_t

from ddtrace.profiling.collector._fast_sampling cimport GeometricSampler

from ddtrace.internal import forksafe
from ddtrace.internal import uwsgi as _uwsgi
from ddtrace.internal.datadog.profiling import ddup
from ddtrace.internal.settings.profiling import config
from ddtrace.profiling import collector
from ddtrace.profiling._threading import get_thread_name


LOG = logging.getLogger(__name__)
HAS_MONITORING = hasattr(sys, "monitoring")
if HAS_MONITORING:
    from ddtrace.internal import monitoring as _monitoring
else:
    _monitoring = None

_GIL_DISABLED = _sysconfig.get_config_var("Py_GIL_DISABLED")

MAX_EXCEPTION_MESSAGE_LEN = 128

# sys.monitoring tool ID for the exception profiler.
# CPython provides IDs 0-5:
#   0 = DEBUGGER_ID
#   1 = COVERAGE_ID (used by dd-trace-py coverage)
#   2 = PROFILER_ID (used by the native stack profiler)
#   3 = used by the shared multiplexer (this module now registers through it)
#   4 = used by the shared multiplexer as a fallback slot
#   5 = OPTIMIZER_ID
# The exception profiler no longer claims a slot directly; it registers its
# RAISE callback through ddtrace.internal.monitoring.register_global().


cdef class _SamplerState:
    """
    Accessed via the single module-level ``_state`` global from the
    sys.monitoring callback

    Free-threaded CPython is guarded in
    ExceptionCollector._start_service; if free-threading support is
    added, these fields need synchronization
    """
    cdef int sampling_interval
    cdef bint collect_message
    cdef uint64_t counter
    cdef uint64_t next_sample
    cdef GeometricSampler sampler

    def __init__(self, int sampling_interval, bint collect_message) -> None:
        self.sampling_interval = sampling_interval
        self.collect_message = collect_message
        self.counter = 0
        self.sampler = GeometricSampler()
        # Draw the first gap like every later one so a fresh collector does not always skip its first
        # sampling_interval - 1 exceptions.
        self.next_sample = self.draw_gap()

    cdef uint64_t draw_gap(self):
        # At least 1: the collector never stops sampling. The shared draw returns 0 only for an invalid
        # mean, which config validation rules out, and returns 1 when every exception is sampled.
        return max(self.sampler.sample(self.sampling_interval), 1)


# Single module-level global: None when inactive, set by ExceptionCollector. This
# is okay to be global. Data race is protected by the GIL and we actually want threads
# to share sampler state, because the profiler is process scoped, not thread scoped
cdef _SamplerState _state = None

# Reentrancy guard: _collect_exception can trigger RAISE callbacks
# (via str(exc_value) raising, or ddup internals). Without this guard,
# the callback would recurse.
cdef bint _collecting = False

# Telemetry counters for exception profiler overhead, reset on each read.
cdef long long _telemetry_events_seen = 0
cdef long long _telemetry_events_sampled = 0


@forksafe.register
def _reset_telemetry_after_fork():
    global _telemetry_events_seen, _telemetry_events_sampled
    _telemetry_events_seen = 0
    _telemetry_events_sampled = 0


def _get_and_reset_exception_telemetry():
    """Return accumulated exception telemetry counters and reset them.

    Called once per flush cycle from the scheduler.
    Returns (events_seen, events_sampled).
    """
    global _telemetry_events_seen, _telemetry_events_sampled
    cdef long long seen = _telemetry_events_seen
    cdef long long sampled = _telemetry_events_sampled
    _telemetry_events_seen = 0
    _telemetry_events_sampled = 0
    return seen, sampled


cdef tuple _current_thread():
    # Look the thread up rather than calling threading.current_thread(), which registers a
    # _DummyThread for any thread it does not know. This callback can run while gevent is
    # monkey-patching threading, and a _DummyThread registered for the main thread then
    # breaks gevent's fork hooks (#22120).
    thread_id = threading.get_ident()
    thread = threading._active.get(thread_id)
    if thread is not None:
        return thread_id, getattr(thread, "native_id", 0) or 0, thread.name or str(thread_id)

    # Only threads that threading does not know pay for the get_native_id() system call.
    return thread_id, _thread.get_native_id(), get_thread_name(thread_id) or str(thread_id)


cdef void _collect_exception(_SamplerState state, object exc_type, object exc_value, object frame, int count) except *:
    if not ddup.is_available:
        return

    cdef object handle = ddup.SampleHandle()
    handle.push_exceptioninfo(exc_type, count)

    # Custom exception __str__ can raise, so guard with fallbacks.
    if state.collect_message:
        try:
            msg = str(exc_value)
            if len(msg) > MAX_EXCEPTION_MESSAGE_LEN:
                exception_message = msg[:MAX_EXCEPTION_MESSAGE_LEN] + "... (truncated)"
            else:
                exception_message = msg
        # We don't know the internal implementation of a potential custom exception
        # raise, so we have to catch all exception types
        except Exception:
            exception_message = "<unprintable exception>"

        handle.push_exception_message(exception_message)

    thread_id, native_id, thread_name = _current_thread()
    handle.push_threadinfo(thread_id, native_id, thread_name)

    handle.push_pyframes(frame)
    handle.push_monotonic_ns(time.monotonic_ns())

    handle.flush_sample()


cpdef void _on_exception(object code, int instruction_offset, object exception):
    """sys.monitoring.RAISE callback — HOT PATH."""
    global _collecting

    if _collecting:
        return

    # Set the reentrancy guard before any attribute access on the exception
    # object. A custom __getattribute__ that raises during the
    # __class__ or __traceback__ lookup would fire another RAISE callback; without
    # the guard that secondary exception could recurse and leak back into user
    # code, replacing the original exception being raised.
    global _telemetry_events_seen, _telemetry_events_sampled
    cdef _SamplerState state
    _collecting = True
    try:
        _telemetry_events_seen += 1

        # Skip control-flow exceptions (iterator/generator termination).
        if isinstance(exception, (StopIteration, GeneratorExit, StopAsyncIteration)):
            return

        # RAISE fires in every frame the exception unwinds through, not just
        # at the raise site. Before invoking this callback CPython appends
        # the current frame to exception.__traceback__, so the traceback
        # length tells us how far the exception has already propagated.
        # A single entry (tb_next is None) is the raise site; more than one
        # is a propagation re-raise in an ancestor frame.
        tb = (<object> exception).__traceback__
        if tb is None or tb.tb_next is not None:
            return

        state = _state
        if state is None:
            return
        state.counter += 1

        if state.counter < state.next_sample:
            return

        state.next_sample = state.draw_gap()
        state.counter = 0

        # Each sampled exception is weighted by sampling_interval (R) so the
        # reported count is an unbiased estimator of the true exception volume
        # E[k * R] = (N/R) * R = N.
        _collect_exception(state, type(exception), exception, tb.tb_frame, state.sampling_interval)
        _telemetry_events_sampled += 1
    except Exception:
        LOG.debug("[profiling] Failed to collect exception", exc_info=True)
    finally:
        _collecting = False


if HAS_MONITORING:
    class _ExceptionMonitoringHandler(_monitoring.MonitoringEventHandler):
        # Expose the guarded Cython callback without a Python forwarding method.
        on_raise = staticmethod(_on_exception)

    _exception_handler = _ExceptionMonitoringHandler()
else:
    _exception_handler = None


class ExceptionCollector(collector.Collector):
    """Collects exception samples using sys.monitoring (Python 3.12+)."""

    def __init__(self, sampling_interval: Optional[int] = None, collect_message: Optional[bool] = None) -> None:
        super().__init__()
        raw_interval = sampling_interval if sampling_interval is not None else config.exception.sampling_interval
        assert raw_interval >= 1, "sampling_interval must be >= 1"
        self._sampling_interval = raw_interval

        self._collect_message = collect_message if collect_message is not None else config.exception.collect_message
        self._monitoring_registered = False

    def _start_service(self) -> None:
        global _state

        if _GIL_DISABLED:
            LOG.debug("[profiling] Exception profiling is not supported on free-threaded CPython, skipping")
            return

        if not HAS_MONITORING:
            LOG.debug("[profiling] Exception profiling only supports Python 3.12+, skipping")
            return

        # Enabling the RAISE event walks the frames of every thread state, which can crash in such a worker.
        if _uwsgi.forked_without_fork_hooks():
            LOG.warning(
                "Exception profiling is disabled in this uWSGI worker because the master forked it without "
                "running the Python fork hooks. Enable the lazy-apps or py-call-uwsgi-fork-hooks uWSGI option "
                "to restore this feature."
            )
            return

        if _state is not None:
            # Reject rather than skip: Service.start() must not mark this
            # collector RUNNING when another instance owns the active
            # registration, and a non-owner stop must never clear it.
            raise collector.CollectorUnavailable("an exception profiler is already running")

        state = _SamplerState(self._sampling_interval, self._collect_message)
        try:
            # Register with the shared multiplexer before writing _state so a
            # registration failure leaves the existing _state untouched.
            # register_global is the atomic claim: it owns the RAISE event and
            # rolls itself back on failure. direct=True keeps CPython calling
            # the guarded Cython callback, as the dedicated slot did before.
            _monitoring.register_global(_exception_handler, direct=True)
        except _monitoring.MonitoringToolUnavailable as e:
            LOG.exception("Failed to set up exception monitoring")
            # Raise instead of returning so Service.start() does not mark this
            # collector RUNNING when monitoring was never actually installed.
            raise collector.CollectorUnavailable from e
        except ValueError as e:
            LOG.exception("Failed to register exception monitoring handler")
            raise collector.CollectorUnavailable from e

        _state = state
        self._monitoring_registered = True
        LOG.debug("[profiling] ExceptionCollector started: interval=%d", _state.sampling_interval)

    def _stop_service(self) -> None:
        global _state

        if not self._monitoring_registered:
            # This collector never owned the registration; leave the active
            # collector's state untouched.
            return

        try:
            _monitoring.unregister_global(_exception_handler)
        except Exception:
            LOG.debug("[profiling] Failed to unregister exception monitoring handler", exc_info=True)

        self._monitoring_registered = False
        _state = None

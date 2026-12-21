from __future__ import annotations

import gc
import logging
import math
import time
from typing import Any
from typing import Iterator
from typing import Optional

from ddtrace.internal import forksafe
from ddtrace.internal._unpatched import _threading as ddtrace_threading
from ddtrace.internal.datadog.profiling import ddup
from ddtrace.internal.datadog.profiling import gc_pause
from ddtrace.profiling import _threading
from ddtrace.profiling import collector


LOG = logging.getLogger(__name__)

_GEN_NAMES: tuple[str, ...] = (
    "gc.collect[gen=0]",
    "gc.collect[gen=1]",
    "gc.collect[gen=2]",
)
_GEN_COUNT: int = len(_GEN_NAMES)
_GC_CONFIG_FRAME: str = "gc.config"
_GC_FILE: str = "gc"
# "gc event"="pause": one pause sample, not a window total (Timeline filter).
_GC_EVENT_PAUSE: str = "pause"
# Timeline pause events: keep pauses at or above this length; shorter ones stay in window totals.
_DEFAULT_PAUSE_EVENT_THRESHOLD_MS: float = 1.0


def _pause_thread_name(thread_id: int, native_thread_id: int) -> str:
    """Flush-time name for a pause sample, only if it still matches the pause-time thread.

    The Python ident can be reused after the pausing thread exits. Use a live name
    only when the live thread's native id matches the one recorded at pause time.
    Skip that check for the main thread: on Python 3.9–3.12 its ``native_id``
    stays stale after ``os.fork()`` while the tracker records the child's tid,
    and the main thread cannot exit/be replaced. PeriodicThread has no
    ``native_id``, so fall back to ``str(thread_id)`` rather than trusting ident
    membership (glibc can reuse the ident for a new periodic). Empty names would
    drop all three labels.
    """
    thread: Optional[Any] = _threading.get_thread_by_id(thread_id)
    if thread is None:
        return str(thread_id)

    try:
        live_native_id: Optional[int] = thread.native_id
    except AttributeError:
        # _DummyThread has no reliable native_id.
        return str(thread_id)

    # MainThread cannot exit; keep its name even when native_id is fork-stale.
    if thread is not ddtrace_threading.main_thread() and live_native_id != native_thread_id:
        return str(thread_id)

    return thread.name or str(thread_id)


def _utf8_safe_thread_name(name: str) -> bytes:
    # push_threadinfo UTF-8-encodes the name; lone surrogates would raise after drain().
    return name.encode("utf-8", errors="backslashreplace")


class GCCollector(collector.Collector):
    """Collect CPython GC pause durations.

    The native tracker times every collection via gc.callbacks. snapshot() drains
    once per flush and emits:

    - Window totals (push_gc_time on gc.collect[gen=N]): sum with count=1, then
      remaining pause counts at zero duration so gc-samples matches the pause count.
    - Per-pause samples for pauses of at least 1 ms: end timestamp, thread labels,
      "gc generation", and "gc event"="pause". Those pauses are excluded from the
      window totals. Near the per-interval cap, only ≥10 ms pauses fill remaining
      slots; past the cap they fall back to totals. Clock/thread ids are captured
      only for kept pauses (native tid at pause time — the thread may exit before
      snapshot(); name is resolved then, and only kept when the live native id still
      matches, or the live thread is MainThread).
    - A gc.config sample per flush; dropped-pause count/ns labels when the event
      cap was hit.

    Thresholds, freeze count, cumulative collections, and skipped pauses are DEBUG-only.
    """

    def __init__(self, pause_event_threshold_ms: Optional[float] = None, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        # Optional override is for tests (0 = every pause; inf = totals only).
        threshold_ms: float = (
            pause_event_threshold_ms if pause_event_threshold_ms is not None else _DEFAULT_PAUSE_EVENT_THRESHOLD_MS
        )
        # inf → None: start() keeps every pause in window totals only.
        self._event_threshold_ns: Optional[int] = None if math.isinf(threshold_ms) else int(threshold_ms * 1_000_000)

    def _start_service(self) -> None:
        if not gc_pause.is_available:
            raise collector.CollectorUnavailable(gc_pause.failure_msg)
        # start/stop must not overlap (Service _service_lock; one collector).
        # start() opens an empty window; last flush drains before collectors stop.
        gc_pause.start(self._event_threshold_ns)
        LOG.debug("[profiling] GCCollector started")

    def _stop_service(self) -> None:
        # Also used by _rollback_start after a failed start.
        if gc_pause.is_available:
            gc_pause.stop()
        LOG.debug("[profiling] GCCollector stopped")

    def snapshot(self) -> None:  # type: ignore[override]
        if not gc_pause.is_available:
            return

        # None if another snapshot() is draining; next call gets those pauses.
        window: Optional[gc_pause.Window] = gc_pause.drain()
        if window is None:
            return

        for gen, pause_ns, end_monotonic_ns, thread_id, native_thread_id in window.events:
            event_handle: ddup.SampleHandle = ddup.SampleHandle()
            # Timeline-only SampleHandle methods via getattr until stubs ship them.
            push_gc_generation: Any = getattr(event_handle, "push_gc_generation")
            push_gc_event: Any = getattr(event_handle, "push_gc_event")
            event_handle.push_gc_time(pause_ns, 1)
            event_handle.push_frame(_GEN_NAMES[gen], _GC_FILE, 0, gen)
            push_gc_generation(gen)
            push_gc_event(_GC_EVENT_PAUSE)
            event_handle.push_monotonic_ns(end_monotonic_ns)
            thread_name: str = _pause_thread_name(thread_id, native_thread_id)
            event_handle.push_threadinfo(thread_id, native_thread_id, _utf8_safe_thread_name(thread_name))
            event_handle.flush_sample()

        for gen in range(_GEN_COUNT):
            n: int = window.pause_count[gen]
            if n == 0:
                continue

            pause_handle: ddup.SampleHandle = ddup.SampleHandle()
            # pause_total_ns is already the window sum; push_gc_time multiplies
            # ns*count (same contract as push_walltime), so pass count=1 for
            # the duration, then add the remaining pause counts with zero
            # duration so gc-samples matches n.
            pause_handle.push_gc_time(window.pause_total_ns[gen], 1)
            if n > 1:
                pause_handle.push_gc_time(0, n - 1)
            pause_handle.push_frame(_GEN_NAMES[gen], _GC_FILE, 0, gen)
            pause_handle.flush_sample()

        config_handle: ddup.SampleHandle = ddup.SampleHandle()
        # Holds dropped-pause labels (no explicit-collect tally here).
        config_handle.push_gc_time(0, 0)
        config_handle.push_frame(_GC_CONFIG_FRAME, _GC_FILE, 0, 0)
        if window.dropped_pauses:
            # Labels only — window totals above already include these pauses.
            push_gc_dropped_pauses: Any = getattr(config_handle, "push_gc_dropped_pauses")
            push_gc_dropped_pause_ns: Any = getattr(config_handle, "push_gc_dropped_pause_ns")
            push_gc_dropped_pauses(window.dropped_pauses)
            push_gc_dropped_pause_ns(window.dropped_pause_ns)
        config_handle.push_monotonic_ns(time.monotonic_ns())
        config_handle.flush_sample()

        if LOG.isEnabledFor(logging.DEBUG):
            thresholds: tuple[int, int, int] = gc.get_threshold()
            enabled: bool = gc.isenabled()
            freeze_count: int = gc.get_freeze_count() if hasattr(gc, "get_freeze_count") else 0
            stats: list[dict[str, int]] = gc.get_stats()
            total_collections: int = sum(int(s.get("collections", 0)) for s in stats)
            LOG.debug(
                "[profiling] GCCollector snapshot: enabled=%s thresholds=%s freeze=%d total_collections=%d skipped=%d",
                enabled,
                thresholds,
                freeze_count,
                total_collections,
                window.skipped,
            )


@forksafe.register
def _reset_after_fork() -> Iterator[None]:
    # Wrapper so this runs before other after-fork hooks regardless of import order.
    # Pause-time threads/locks are not in the child.
    if gc_pause.is_available:
        gc_pause.reset_after_fork()

    yield

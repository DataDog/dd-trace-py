from __future__ import annotations

import gc
import logging
import math
import time
from typing import Any
from typing import Callable
from typing import Iterator
from typing import Optional
import weakref

from ddtrace.internal import forksafe
from ddtrace.internal._unpatched import _threading as ddtrace_threading
from ddtrace.internal._unpatched import threading_Lock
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
    """Collect CPython GC pause durations and explicit gc.collect() call counts.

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
    - A gc.config sample per flush carrying the interval's explicit gc.collect()
      tally in gc-samples, plus dropped-pause count/ns labels when the event cap
      was hit.

    Thresholds, freeze count, cumulative collections, and skipped pauses are DEBUG-only.
    """

    _orig_collect: Callable[..., int]
    _installed_collect: Optional[Callable[..., int]]
    _patch_active: bool

    def __init__(self, pause_event_threshold_ms: Optional[float] = None, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        # Optional override is for tests (0 = every pause; inf = totals only).
        threshold_ms: float = (
            pause_event_threshold_ms if pause_event_threshold_ms is not None else _DEFAULT_PAUSE_EVENT_THRESHOLD_MS
        )
        # inf → None: start() keeps every pause in window totals only.
        self._event_threshold_ns: Optional[int] = None if math.isinf(threshold_ms) else int(threshold_ms * 1_000_000)
        self._explicit_count: int = 0
        # A plain lock, not forksafe.Lock(): every gc.collect() call takes it, and the
        # forksafe proxy makes each acquire and release many times slower. Created once: a
        # restart that replaced it would leave a caller between its acquire and release to
        # release the new, unheld lock, raising into gc.collect(). A fork can inherit it held
        # by a thread that the child does not have, so _reset_after_fork resets it in place
        # in the child.
        self._lock: threading_Lock = threading_Lock()
        _collectors_with_plain_locks.add(self)

    def _start_service(self) -> None:
        if not gc_pause.is_available:
            raise collector.CollectorUnavailable(gc_pause.failure_msg)
        self._explicit_count = 0
        # Set before publishing gc.collect so a concurrent/reentrant caller
        # into _patched_collect never sees a missing attribute.
        self._patch_active = True
        # Bound-method lookups allocate a new object each time; cache once so
        # teardown can identity-check the installed callable. If a later wrapper
        # sat on top of ours at stop(), we keep _installed_collect and stay a
        # pass-through until restart. But if the application restored the
        # pre-profiler gc.collect while we still held that handle, treat it as
        # uninstalled and wrap again — otherwise every later restart would skip
        # installation and leave explicit calls uncounted.
        installed: Optional[Callable[..., int]] = getattr(self, "_installed_collect", None)
        orig_collect: Optional[Callable[..., int]] = getattr(self, "_orig_collect", None)
        if installed is None or (orig_collect is not None and gc.collect is orig_collect):
            if installed is None:
                self._orig_collect = gc.collect
            self._installed_collect = self._make_collect_wrapper()
            gc.collect = self._installed_collect
        # start/stop must not overlap (Service _service_lock; one collector).
        # start() opens an empty window; last flush drains before collectors stop.
        gc_pause.start(self._event_threshold_ns)
        LOG.debug("[profiling] GCCollector started")

    def _stop_service(self) -> None:
        self._patch_active = False
        # Also used by _rollback_start after a failed start.
        if gc_pause.is_available:
            gc_pause.stop()
        installed: Optional[Callable[..., int]] = getattr(self, "_installed_collect", None)
        if installed is not None and gc.collect is installed:
            gc.collect = self._orig_collect
            self._installed_collect = None
        LOG.debug("[profiling] GCCollector stopped")

    def _make_collect_wrapper(self) -> Callable[..., int]:
        patched_collect: Callable[..., int] = self._patched_collect

        def collect(*args: Any, **kwargs: Any) -> int:
            return patched_collect(*args, **kwargs)

        # pickle and cloudpickle store a function by module and name. Named as the
        # function it replaces, gc.collect still pickles as a reference to gc.collect
        # (multiprocessing, dask client.run(gc.collect)), not as this collector and
        # its unpicklable lock.
        collect.__module__ = "gc"
        collect.__name__ = "collect"
        collect.__qualname__ = "collect"
        return collect

    def _patched_collect(self, *args: Any, **kwargs: Any) -> int:
        # When stop cannot unwrap because a later wrapper sits on top, keep the
        # old patch in the chain as a pass-through. Restart re-activates counting
        # without wrapping again (that would cycle through the old bound method).
        if self._patch_active:
            # Skip the counter if snapshot() already holds the lock. Waiting
            # would deadlock when a signal handler or debugger calls
            # gc.collect on this same thread. Always forward to the original.
            if self._lock.acquire(False):
                try:
                    self._explicit_count += 1
                finally:
                    self._lock.release()
        # Pass on exactly what the caller gave: an earlier gc.collect wrapper may not take a generation.
        return self._orig_collect(*args, **kwargs)

    def snapshot(self) -> None:  # type: ignore[override]
        if not gc_pause.is_available:
            return

        # None if another snapshot() is draining; next call gets those pauses.
        window: Optional[gc_pause.Window] = gc_pause.drain()
        if window is None:
            return
        # The count waits for the next snapshot if a patched collect holds the lock. Waiting
        # would hang shutdown when a signal interrupts the main thread mid-_patched_collect.
        explicit: int = 0
        if self._lock.acquire(False):
            try:
                explicit = self._explicit_count
                self._explicit_count = 0
            finally:
                self._lock.release()

        for gen, pause_ns, end_monotonic_ns, thread_id, native_thread_id in window.events:
            event_handle: ddup.SampleHandle = ddup.SampleHandle()
            event_handle.push_gc_time(pause_ns, 1)
            event_handle.push_frame(_GEN_NAMES[gen], _GC_FILE, 0, gen)
            event_handle.push_gc_generation(gen)
            event_handle.push_gc_event(_GC_EVENT_PAUSE)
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
        # Native GC samples carry both gc-time and gc-samples. An explicit
        # gc.collect() has no pause duration of its own here, so add only its
        # event count to gc-samples. Dropped-pause labels ride on the same sample.
        config_handle.push_gc_time(0, explicit)
        config_handle.push_frame(_GC_CONFIG_FRAME, _GC_FILE, 0, 0)
        if window.dropped_pauses:
            # Labels only — window totals above already include these pauses.
            config_handle.push_gc_dropped_pauses(window.dropped_pauses)
            config_handle.push_gc_dropped_pause_ns(window.dropped_pause_ns)
        config_handle.push_monotonic_ns(time.monotonic_ns())
        config_handle.flush_sample()

        if LOG.isEnabledFor(logging.DEBUG):
            thresholds: tuple[int, int, int] = gc.get_threshold()
            enabled: bool = gc.isenabled()
            freeze_count: int = gc.get_freeze_count() if hasattr(gc, "get_freeze_count") else 0
            stats: list[dict[str, int]] = gc.get_stats()
            total_collections: int = sum(int(s.get("collections", 0)) for s in stats)
            LOG.debug(
                "[profiling] GCCollector snapshot: enabled=%s thresholds=%s freeze=%d total_collections=%d "
                "explicit_collect=%d skipped=%d",
                enabled,
                thresholds,
                freeze_count,
                total_collections,
                explicit,
                window.skipped,
            )


_collectors_with_plain_locks: weakref.WeakSet[GCCollector] = weakref.WeakSet()


@forksafe.register
def _reset_after_fork() -> Iterator[None]:
    # Wrapper so this runs before other after-fork hooks regardless of import order.
    # Pause-time threads/locks and a collector's lock are not in the child.
    if gc_pause.is_available:
        gc_pause.reset_after_fork()
    for col in list(_collectors_with_plain_locks):
        col._lock._at_fork_reinit()  # type: ignore[attr-defined]
        # The parent's profile reports the calls it counted.
        col._explicit_count = 0
    yield

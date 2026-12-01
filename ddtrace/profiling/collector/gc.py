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
from ddtrace.internal._unpatched import threading_Lock
from ddtrace.internal.datadog.profiling import ddup
from ddtrace.internal.datadog.profiling import gc_pause
from ddtrace.internal.settings.profiling import config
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
# String "gc event" label value: this sample is one pause (not a window total).
# Backend Timeline filter keys on getStringLabel("gc event") == "pause".
_GC_EVENT_PAUSE: str = "pause"


class GCCollector(collector.Collector):
    """Collect CPython GC pause durations and explicit gc.collect() call counts.

    The native _gc_pause tracker times every collection from its own gc.callbacks
    entry. snapshot() drains it once per profile flush interval and emits samples.

    Data emitted:
    - GC time samples (push_gctime) attributed to synthetic gc.collect[gen=N]
      frames. These appear as libdatadog gc-time / gc-samples (GC Time view).
      The window sum is pushed with count=1 (push_gctime multiplies ns*count,
      same as walltime), then remaining pause counts are added with zero
      duration so gc-samples matches the pause count.
    - Pauses at or above DD_PROFILING_GC_TIME_PAUSE_EVENT_THRESHOLD_MS are
      also emitted one sample each, with an end timestamp, thread labels, a
      numeric "gc generation" label, and string "gc event"="pause" so the
      backend can tell a single pause from a window total. Their time is
      not also added to the window totals. The last slots before the
      per-interval cap only take pauses of 10 ms or more, and pauses past
      the cap fall back to the totals. The tracker reads the clock and
      thread ids only for the pauses it keeps, and records the native
      thread id then, since the thread may exit before snapshot(); the
      thread name is resolved at snapshot() time.
    - A gc.config snapshot sample per flush carrying the interval's explicit
      gc.collect() tally in the native gc-samples field. When pauses missed
      the event cap, numeric "gc dropped pauses" and "gc dropped pause ns"
      labels give their count and total duration.

    Thresholds, freeze count, cumulative collection totals, and pauses the
    tracker skipped are DEBUG-only.
    """

    _orig_collect: Callable[..., int]
    _installed_collect: Optional[Callable[..., int]]
    _patch_active: bool

    def __init__(self, pause_event_threshold_ms: Optional[float] = None, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        threshold_ms: float = (
            pause_event_threshold_ms
            if pause_event_threshold_ms is not None
            else config.gc_time.pause_event_threshold_ms
        )
        # The setting accepts inf, which start() takes as None: no pause gets a sample of its own.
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
        # teardown can identity-check the installed callable.
        installed: Optional[Callable[..., int]] = getattr(self, "_installed_collect", None)
        if installed is None:
            self._orig_collect = gc.collect
            self._installed_collect = self._make_collect_wrapper()
            gc.collect = self._installed_collect
        # The tracker needs start() and stop() never to overlap: Service runs them under
        # _service_lock, and the profiler runs one GCCollector at a time. start() begins
        # an empty window, and the profiler's last flush drains before its collectors stop.
        gc_pause.start(self._event_threshold_ns)
        LOG.debug("GCCollector started")

    def _stop_service(self) -> None:
        self._patch_active = False
        # _rollback_start also runs this after a start that raised.
        if gc_pause.is_available:
            gc_pause.stop()
        installed: Optional[Callable[..., int]] = getattr(self, "_installed_collect", None)
        if installed is not None and gc.collect is installed:
            gc.collect = self._orig_collect
            self._installed_collect = None
        LOG.debug("GCCollector stopped")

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
        # None while another snapshot() is draining. Nothing is lost: the next call gets these pauses.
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
            event_handle.push_gctime(pause_ns, 1)
            event_handle.push_frame(_GEN_NAMES[gen], _GC_FILE, 0, gen)
            event_handle.push_gc_generation(gen)
            event_handle.push_gc_event(_GC_EVENT_PAUSE)
            event_handle.push_monotonic_ns(end_monotonic_ns)
            # push_threadinfo drops all three labels when the name is empty.
            thread_name: str = _threading.get_thread_name(thread_id) or str(thread_id)
            event_handle.push_threadinfo(thread_id, native_thread_id, thread_name)
            event_handle.flush_sample()

        for gen in range(_GEN_COUNT):
            n: int = window.pause_count[gen]
            if n == 0:
                continue
            pause_handle: ddup.SampleHandle = ddup.SampleHandle()
            # pause_total_ns is already the window sum; push_gctime multiplies
            # ns*count (same contract as push_walltime), so pass count=1 for
            # the duration, then add the remaining pause counts with zero
            # duration so gc-samples matches n.
            pause_handle.push_gctime(window.pause_total_ns[gen], 1)
            if n > 1:
                pause_handle.push_gctime(0, n - 1)
            pause_handle.push_frame(_GEN_NAMES[gen], _GC_FILE, 0, gen)
            pause_handle.push_monotonic_ns(time.monotonic_ns())
            pause_handle.flush_sample()

        config_handle: ddup.SampleHandle = ddup.SampleHandle()
        # Native GC samples carry both gc-time and gc-samples. An explicit
        # gc.collect() has no pause duration of its own here, so add only its
        # event count to gc-samples.
        config_handle.push_gctime(0, explicit)
        config_handle.push_frame(_GC_CONFIG_FRAME, _GC_FILE, 0, 0)
        if window.dropped_pauses:
            # Labels, not values: the window totals above already include these pauses.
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
                "GCCollector snapshot: enabled=%s thresholds=%s freeze=%d total_collections=%d "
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
    # A wrapper, so the reset runs before every regular after-fork hook in the child,
    # whatever the import order. The threads that held the tracker's locks or a
    # collector's lock, or were in the middle of a collection, are not in the child.
    if gc_pause.is_available:
        gc_pause.reset_after_fork()
    for col in list(_collectors_with_plain_locks):
        col._lock._at_fork_reinit()  # type: ignore[attr-defined]
        # The parent's profile reports the calls it counted.
        col._explicit_count = 0
    yield

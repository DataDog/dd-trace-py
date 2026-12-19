from __future__ import annotations

import gc
import logging
from typing import Any
from typing import Iterator
from typing import Optional

from ddtrace.internal import forksafe
from ddtrace.internal.datadog.profiling import ddup
from ddtrace.internal.datadog.profiling import gc_pause
from ddtrace.profiling import collector


LOG = logging.getLogger(__name__)

_GEN_NAMES: tuple[str, ...] = (
    "gc.collect[gen=0]",
    "gc.collect[gen=1]",
    "gc.collect[gen=2]",
)
_GEN_COUNT: int = len(_GEN_NAMES)
_GC_FILE: str = "gc"


class GCCollector(collector.Collector):
    """Collect CPython GC pause durations.

    The native _gc_pause tracker times every collection from its own gc.callbacks
    entry. snapshot() drains it once per profile flush interval and emits samples.

    Data emitted:
    - GC time samples (push_gc_time) attributed to synthetic gc.collect[gen=N]
      frames. These appear as libdatadog gc-time / gc-samples (GC Time view).
      The window sum is pushed with count=1 (push_gc_time multiplies ns*count,
      same as walltime), then remaining pause counts are added with zero
      duration so gc-samples matches the pause count.

    Thresholds, freeze count, cumulative collection totals, and pauses the
    tracker skipped are DEBUG-only.
    """

    def _start_service(self) -> None:
        if not gc_pause.is_available:
            raise collector.CollectorUnavailable(gc_pause.failure_msg)
        # The tracker needs start() and stop() never to overlap: Service runs them under
        # _service_lock, and the profiler runs one GCCollector at a time. start() begins
        # an empty window, and the profiler's last flush drains before its collectors stop.
        gc_pause.start(None)
        LOG.debug("[profiling] GCCollector started")

    def _stop_service(self) -> None:
        # _rollback_start also runs this after a start that raised.
        if gc_pause.is_available:
            gc_pause.stop()
        LOG.debug("[profiling] GCCollector stopped")

    def snapshot(self) -> None:  # type: ignore[override]
        if not gc_pause.is_available:
            return

        # None while another snapshot() is draining. Nothing is lost: the next call gets these pauses.
        window: Optional[gc_pause.Window] = gc_pause.drain()
        if window is None:
            return

        for gen in range(_GEN_COUNT):
            n: int = window.pause_count[gen]
            if n == 0:
                continue

            pause_handle: ddup.SampleHandle = ddup.SampleHandle()
            # pause_total_ns is already the window sum; push_gc_time multiplies
            # ns*count (same contract as push_walltime), so pass count=1 for
            # the duration, then add the remaining pause counts with zero
            # duration so gc-samples matches n.
            # push_gc_time via getattr until ddtrace-native stubs ship it.
            push_gc_time: Any = getattr(pause_handle, "push_gc_time")
            push_gc_time(window.pause_total_ns[gen], 1)
            if n > 1:
                push_gc_time(0, n - 1)
            pause_handle.push_frame(_GEN_NAMES[gen], _GC_FILE, 0, gen)
            pause_handle.flush_sample()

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
    # A wrapper, so the reset runs before every regular after-fork hook in the child,
    # whatever the import order. The threads that held the tracker's locks or were in
    # the middle of a collection are not in the child.
    if gc_pause.is_available:
        gc_pause.reset_after_fork()

    yield

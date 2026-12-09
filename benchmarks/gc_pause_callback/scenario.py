"""Benchmark GC collect cost with the native pause tracker off, aggregate-only, or recording events.

The extension is inert until a caller starts it. These modes establish the per-collection
overhead of the callback path before the profiler collector arms it.

The scenario source ships with the candidate. Baseline wheels that predate the ``gc_pause``
package still run the same timed ``gc.collect`` loop with the tracker absent (same measured
work as mode ``off``), so the job produces baseline artifacts instead of ImportError.
"""

from collections.abc import Callable
from collections.abc import Generator
import gc
import time
from types import ModuleType
from typing import Optional

import bm


# short_pause_event_limit in _gc_pause_core.hpp is 960. Stay under that so every timed
# collection still records an event; drain between batches outside the measured interval.
_EVENTS_BATCH: int = 512

_gc_pause_pkg: Optional[ModuleType]
try:
    from ddtrace.internal.datadog.profiling import gc_pause as _gc_pause_pkg
except ImportError:
    # Baseline ddtrace has no gc_pause package yet.
    _gc_pause_pkg = None

_gc_pause_ext: Optional[ModuleType] = None
if _gc_pause_pkg is not None and _gc_pause_pkg.is_available:
    from ddtrace.internal.datadog.profiling.gc_pause import _gc_pause as _gc_pause_ext


def _require_extension() -> ModuleType:
    """Return the native module, or raise if this wheel should have built it."""
    if _gc_pause_pkg is None:
        raise RuntimeError("gc_pause is not importable in this ddtrace install")
    if not _gc_pause_pkg.is_available:
        raise RuntimeError(_gc_pause_pkg.failure_msg)
    if _gc_pause_ext is None:
        raise RuntimeError("gc_pause package loaded but _gc_pause extension is missing")
    return _gc_pause_ext


def _time_collect_batches(loops: int, generation: int, after_batch: Optional[Callable[[], None]]) -> float:
    """Time ``loops`` collections in batches; optionally drain between batches outside the timer."""
    elapsed: float = 0.0
    for offset in range(0, loops, _EVENTS_BATCH):
        batch: int = min(_EVENTS_BATCH, loops - offset)
        # Same freeze as _timed_run: keep setup heap out of the timed collections.
        gc.collect()
        gc.freeze()
        try:
            t0: float = time.perf_counter()
            for _ in range(batch):
                junk: list[object] = [object() for _ in range(100)]
                del junk
                gc.collect(generation)
            elapsed += time.perf_counter() - t0
        finally:
            gc.unfreeze()
        if after_batch is not None:
            after_batch()
    return elapsed


class GCPauseCallback(bm.Scenario):  # type: ignore[misc]
    mode: str  # "off" | "aggregate" | "events"
    generation: int

    def run(self) -> Generator[Callable[[int], None], None]:
        generation: int = self.generation

        def _(loops: int) -> None:
            for _ in range(loops):
                junk: list[object] = [object() for _ in range(100)]
                del junk
                gc.collect(generation)

        # Predating baseline: no package to arm; still time bare collections.
        if _gc_pause_pkg is None:
            yield _
            return

        ext: ModuleType = _require_extension()
        ext.stop()
        if self.mode == "aggregate":
            ext.start(None)
        elif self.mode == "events":
            ext.start(0)
        elif self.mode != "off":
            raise ValueError(f"unknown mode: {self.mode}")

        try:
            yield _
        finally:
            ext.stop()
            ext.drain()

    def _pyperf(self, loops: int) -> float:
        if self.mode != "events":
            dt: float = float(self._timed_run(loops))
            return dt
        return self._pyperf_events(loops)

    def _pyperf_events(self, loops: int) -> float:
        generation: int = self.generation

        if _gc_pause_pkg is None:
            return _time_collect_batches(loops, generation, None)

        ext: ModuleType = _require_extension()
        ext.stop()
        ext.start(0)
        try:
            return _time_collect_batches(loops, generation, ext.drain)
        finally:
            ext.stop()
            ext.drain()

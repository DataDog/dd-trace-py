"""Benchmark GC collect cost with the native pause tracker off, aggregate-only, or recording events.

The extension is inert until a caller starts it. These modes establish the per-collection
overhead of the callback path before the profiler collector arms it.
"""

from collections.abc import Callable
from collections.abc import Generator
import gc
import time

import bm


# short_pause_event_limit in _gc_pause_core.hpp is 960. Stay under that so every timed
# collection still records an event; drain between batches outside the measured interval.
_EVENTS_BATCH: int = 512


class GCPauseCallback(bm.Scenario):  # type: ignore[misc]
    mode: str  # "off" | "aggregate" | "events"
    generation: int

    def run(self) -> Generator[Callable[[int], None], None]:
        from ddtrace.internal.datadog.profiling import gc_pause
        from ddtrace.internal.datadog.profiling.gc_pause import _gc_pause

        if not gc_pause.is_available:
            raise RuntimeError(gc_pause.failure_msg)

        _gc_pause.stop()
        if self.mode == "aggregate":
            _gc_pause.start(None)
        elif self.mode == "events":
            _gc_pause.start(0)
        elif self.mode != "off":
            raise ValueError(f"unknown mode: {self.mode}")

        generation: int = self.generation

        def _(loops: int) -> None:
            for _ in range(loops):
                junk: list[object] = [object() for _ in range(100)]
                del junk
                gc.collect(generation)

        try:
            yield _
        finally:
            _gc_pause.stop()
            _gc_pause.drain()

    def _pyperf(self, loops: int) -> float:
        if self.mode != "events":
            dt: float = float(self._timed_run(loops))
            return dt
        return self._pyperf_events(loops)

    def _pyperf_events(self, loops: int) -> float:
        from ddtrace.internal.datadog.profiling import gc_pause
        from ddtrace.internal.datadog.profiling.gc_pause import _gc_pause

        if not gc_pause.is_available:
            raise RuntimeError(gc_pause.failure_msg)

        _gc_pause.stop()
        _gc_pause.start(0)
        generation: int = self.generation
        elapsed: float = 0.0
        try:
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
                # Clear the window between batches so the next timed collect still records.
                _gc_pause.drain()
        finally:
            _gc_pause.stop()
            _gc_pause.drain()
        return elapsed

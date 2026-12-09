"""Benchmark GC collect cost with the native pause tracker off, aggregate-only, or recording events.

The extension is inert until a caller starts it. These modes establish the per-collection
overhead of the callback path before the profiler collector arms it.
"""

from collections.abc import Callable
from collections.abc import Generator
import gc

import bm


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

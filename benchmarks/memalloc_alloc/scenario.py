"""Memalloc alloc-path microbench: collector off vs on for a fixed allocate loop.

Mirrors tests/profiling/collector/test_memalloc.py::test_memalloc_speed
(_allocate_1k under MemoryCollector) as a discoverable scripts/run-benchmarks
scenario. Deep-stack configs exercise stack-walk cost under different
max_nframe caps.
"""

from typing import Callable
from typing import Generator
from typing import Optional

import bm

from ddtrace.internal.datadog.profiling import ddup
from ddtrace.profiling.collector import memalloc


def _allocate_nk(n: int) -> list[object]:
    return [object() for _ in range(n)]


def _allocate_at_depth(depth: int, n: int) -> list[object]:
    if depth <= 1:
        return _allocate_nk(n)
    return _allocate_at_depth(depth - 1, n)


def _allocate_large_at_depth(depth: int, size: int) -> bytearray:
    if depth <= 1:
        return bytearray(size)
    return _allocate_large_at_depth(depth - 1, size)


class MemallocAlloc(bm.Scenario):  # type: ignore[misc]
    collector_enabled: bool
    heap_sample_size: int
    max_nframe: int
    stack_depth: int
    allocs_per_call: int

    def run(self) -> Generator[Callable[[int], None], None, None]:
        allocs_per_call: int = self.allocs_per_call
        stack_depth: int = self.stack_depth
        collector_enabled: bool = self.collector_enabled
        heap_sample_size: int = self.heap_sample_size
        max_nframe: int = self.max_nframe

        collector: Optional[memalloc.MemoryCollector] = None
        if collector_enabled:
            collector = memalloc.MemoryCollector(
                max_nframe=max_nframe,
                heap_sample_size=heap_sample_size,
            )
            collector.start()
            # bm.Scenario._timed_run calls run() once per pyperf value, so the
            # collector (and its traceback pool) is cold each time. Warm outside
            # the timed region with allocate/free cycles at the configured depth
            # so sampled TBs return to the pool before the timed loop.
            warmup_rounds: int = 4
            chunk_size: int = max(heap_sample_size // warmup_rounds, 1)
            for _warmup_i in range(warmup_rounds):
                junk_list: list[object] = _allocate_at_depth(stack_depth, allocs_per_call)
                junk_bytes: bytearray = _allocate_large_at_depth(stack_depth, chunk_size)
                del junk_list
                del junk_bytes

        def _(loops: int) -> None:
            for _ in range(loops):
                _allocate_at_depth(stack_depth, allocs_per_call)

        try:
            yield _
        finally:
            if collector is not None:
                collector.stop()
                # Sampled allocs land in the process-global ddup profile; reset
                # outside the timed region so later values do not reuse it.
                if ddup.is_available:
                    ddup.reset()

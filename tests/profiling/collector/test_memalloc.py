from __future__ import annotations

from collections.abc import Sequence
import gc
import inspect
import itertools
import json
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import threading
from tracemalloc import Statistic
from types import CodeType
from types import FrameType
from types import FunctionType
from typing import TYPE_CHECKING
from typing import Any
from typing import Callable
from typing import Optional
from typing import Union
from typing import cast

import pytest

from ddtrace.internal.datadog.profiling import ddup
from ddtrace.internal.settings.profiling import ProfilingConfig
from ddtrace.internal.settings.profiling import _derive_default_heap_sample_size  # type: ignore[attr-defined]
from ddtrace.profiling.collector import memalloc
from tests.profiling.collector import pprof_utils
from tests.subprocesstest import PythonProcess


if TYPE_CHECKING:
    # We need the pyright: ignore because pprof_pb2 does not exist as a real module, only as a pyi.
    from tests.profiling.collector import pprof_pb2  # pyright: ignore[reportMissingModuleSource]


PY_315_OR_ABOVE: bool = sys.version_info[:2] >= (3, 15)
PY_314_OR_ABOVE = sys.version_info[:2] >= (3, 14)
PY_313_OR_ABOVE = sys.version_info[:2] >= (3, 13)
PY_312_OR_ABOVE = sys.version_info[:2] >= (3, 12)
PY_311_OR_ABOVE = sys.version_info[:2] >= (3, 11)

# Minimum heap-space value at which a live sample attributed to
# one() is considered as an actual, un-freed one() result object
# rather than a CPython-internal allocation.
# The number is chosen to be in the middle of what would be too
# low and too high to allow some margin against false positives
# and negatives.
ONE_RESULT_MIN_ALLOC_SIZE = 1536 if PY_313_OR_ABOVE else 256


def _allocate_1k() -> list[object]:
    return [object() for _ in range(1000)]


_ALLOC_LINE_NUMBER = _allocate_1k.__code__.co_firstlineno + 1


def _setup_profiling_prelude(tmp_path: Path, test_name: str) -> str:
    """Setup ddup configuration and return the output filename for pprof parsing.

    Args:
        tmp_path: pytest tmp_path fixture
        test_name: Name of the test (used for service name and output filename)

    Returns:
        output_filename: The full path to the pprof output file (with PID suffix)
    """
    pprof_prefix = str(tmp_path / test_name)
    output_filename = pprof_prefix + "." + str(os.getpid())

    ddup.config(
        service=test_name,
        version="test",
        env="test",
        output_filename=pprof_prefix,
    )
    ddup.start()

    return output_filename


def _assert_valid_memory_samples(
    profile: "pprof_pb2.Profile", heap_space_idx: int, alloc_space_idx: int, alloc_count_idx: int
) -> None:
    # NOTE: The exported pprof profile can include non-memory samples, whose memory
    # values are all zero. Check non-negativity without requiring a positive memory value.
    for sample in profile.sample:
        assert sample.value[heap_space_idx] >= 0, (
            f"heap-space should be non-negative, got {sample.value[heap_space_idx]}"
        )
        assert sample.value[alloc_space_idx] >= 0, (
            f"alloc-space should be non-negative, got {sample.value[alloc_space_idx]}"
        )
        assert sample.value[alloc_count_idx] >= 0, (
            f"alloc-samples should be non-negative, got {sample.value[alloc_count_idx]}"
        )


# This test is marked as subprocess as it changes default heap sample size
@pytest.mark.subprocess(
    env=dict(DD_PROFILING_HEAP_SAMPLE_SIZE="1024", DD_PROFILING_OUTPUT_PPROF="/tmp/test_heap_samples_collected")
)
def test_heap_samples_collected() -> None:
    import os

    from ddtrace.profiling.profiler import Profiler
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.test_memalloc import _allocate_1k

    # Test for https://github.com/DataDog/dd-trace-py/issues/11069
    pprof_prefix = os.environ["DD_PROFILING_OUTPUT_PPROF"]
    output_filename = pprof_prefix + "." + str(os.getpid())

    p = Profiler()
    p.start()
    x = _allocate_1k()  # noqa: F841
    p.stop()

    profile = pprof_utils.parse_newest_profile(output_filename)
    samples = pprof_utils.get_samples_with_value_type(profile, "heap-space")
    assert len(samples) > 0

    # Verify heap-live-samples is also present and populated alongside heap-space
    heap_live_samples = pprof_utils.get_samples_with_value_type(profile, "heap-live-samples")
    assert len(heap_live_samples) > 0


def test_memory_collector(tmp_path: Path) -> None:
    output_filename = _setup_profiling_prelude(tmp_path, "test_memory_collector")

    mc = memalloc.MemoryCollector(heap_sample_size=256)
    with mc:
        live_objects = _allocate_1k()  # noqa: F841
        mc.snapshot()

    ddup.upload()

    profile = pprof_utils.parse_newest_profile(output_filename)
    # Gets samples with alloc-space > 0
    samples = pprof_utils.get_samples_with_value_type(profile, "alloc-space")

    assert len(samples) > 0

    alloc_samples_idx = pprof_utils.get_sample_type_index(profile, "alloc-samples")
    for sample in samples:
        # We also want to check 'alloc-samples' is > 0.
        assert sample.value[alloc_samples_idx] > 0

    # Verify heap-live-samples are present for live heap objects
    heap_live_samples = pprof_utils.get_samples_with_value_type(profile, "heap-live-samples")
    assert len(heap_live_samples) > 0, "Expected heap-live-samples in profile"

    # We also want to assert that there's a sample that's coming from _allocate_1k()
    # And also assert that it's actually coming from _allocate_1k()
    pprof_utils.assert_profile_has_sample(
        profile,
        samples,
        expected_sample=pprof_utils.StackEvent(
            # Memory profiler uses Python C APIs to get thread id and there's
            # no Python C API to get thread name. We can consider using Echion's
            # ThreadInfoMap to get thread_name. DataDog::Sample::push_threadinfo()
            # uses thread_id as a fallback for thread_name.
            thread_name=str(threading.main_thread().ident),
            thread_id=threading.main_thread().ident,
            locations=[
                pprof_utils.StackLocation(
                    function_name="_allocate_1k", filename="test_memalloc.py", line_no=_ALLOC_LINE_NUMBER
                )
            ],
        ),
    )


def test_memory_collector_ignore_profiler(tmp_path: Path) -> None:
    output_filename = _setup_profiling_prelude(tmp_path, "test_memory_collector_ignore_profiler")

    mc = memalloc.MemoryCollector(ignore_profiler=True)
    quit_thread = threading.Event()

    with mc:

        def alloc() -> None:
            _allocate_1k()
            quit_thread.wait()

        alloc_thread = threading.Thread(name="allocator", target=alloc)
        alloc_thread._ddtrace_profiling_ignore = True  # type: ignore[attr-defined]
        alloc_thread.start()

        mc.snapshot()

    # We need to wait for the data collection to happen so it gets the `_ddtrace_profiling_ignore` Thread attribute from
    # the global thread list.
    quit_thread.set()
    alloc_thread.join()

    ddup.upload()

    try:
        pprof_utils.parse_newest_profile(output_filename)
    except AssertionError as e:
        assert "No samples found" in str(e)


@pytest.mark.subprocess(
    env=dict(DD_PROFILING_HEAP_SAMPLE_SIZE="8", DD_PROFILING_OUTPUT_PPROF="/tmp/test_heap_profiler_large_heap_overhead")
)
def test_heap_profiler_large_heap_overhead() -> None:
    # NOTE: A regression test for integer arithmetic bugs.
    from ddtrace.profiling.profiler import Profiler
    from tests.profiling.collector.test_memalloc import one

    p = Profiler()
    p.start()

    count = 100_000
    thing_size = 32

    junk = []
    for _ in range(count):
        b1 = one(thing_size)
        b2 = one(2 * thing_size)
        b3 = one(3 * thing_size)
        b4 = one(4 * thing_size)
        t = (b1, b2, b3, b4)
        junk.append(t)

    del junk

    p.stop()


# one, two, three, and four exist to give us distinct things
# we can find in the profile without depending on something
# like the line number at which an allocation happens.
# On Python 3.13+ bytearray's buffer is PYMEM_DOMAIN_MEM. These helpers still
# use (None,) * N there so sample-count / tracemalloc tests keep a stable
# OBJ-sized vehicle; MEM coverage for bytearray is test_bytearray_tracked_on_py313.
def one(size: int) -> Union[tuple[None, ...], bytearray]:
    return (None,) * size if PY_313_OR_ABOVE else bytearray(size)


def two(size: int) -> Union[tuple[None, ...], bytearray]:
    return (None,) * size if PY_313_OR_ABOVE else bytearray(size)


def three(size: int) -> Union[tuple[None, ...], bytearray]:
    return (None,) * size if PY_313_OR_ABOVE else bytearray(size)


def four(size: int) -> Union[tuple[None, ...], bytearray]:
    return (None,) * size if PY_313_OR_ABOVE else bytearray(size)


def _create_allocation(size: int) -> Union[tuple[None, ...], bytearray]:
    return (None,) * size if PY_313_OR_ABOVE else bytearray(size)


def _allocate_with_lone_surrogate_filename(nallocs: int = 2_000) -> None:
    """Allocate from a function whose co_filename cannot be UTF-8 encoded.

    The filename contains a lone surrogate, which makes PyUnicode_AsUTF8AndSize()
    fail when the memory collector serializes frame filenames.

    This is used by memalloc tests to exercise the internal
    PyUnicode_AsUTF8AndSize failure path in memalloc stack serialization.
    """
    namespace: dict[str, object] = {}
    compiled_code: CodeType = compile(
        "def _alloc_from_bad_filename(nallocs):\n    for _ in range(nallocs):\n        object()\n",
        "\udcff_memalloc_bad_filename.py",
        "exec",
    )
    with pytest.raises(UnicodeEncodeError):
        compiled_code.co_filename.encode("utf-8", "strict")
    # NOTE: exec defines the function in the namespace, so that we can call it
    # later.
    exec(compiled_code, namespace)
    alloc = cast(Callable[[int], None], namespace["_alloc_from_bad_filename"])
    alloc(nallocs)


class HeapInfo:
    def __init__(self, count: int, size: int) -> None:
        self.count = count
        self.size = size


def has_function_in_profile_sample(
    profile: pprof_pb2.Profile,
    sample: pprof_pb2.Sample,
    function_or_name: Union[Callable[..., object], str],
    leaf_only: bool = False,
) -> bool:
    """Check if a pprof profile sample contains a function in its stack trace.

    Args:
        profile: The pprof profile
        sample: The sample to check
        function_or_name: Either a function object (callable) or a string function name.
                         If a function object is provided, its qualified name will be used
                         for Python 3.11+, otherwise its __name__ will be used.
        leaf_only: Only match the innermost frame, i.e. allocations made by the function itself
                   rather than by Python code it called.
    """
    # Get the expected function name
    if callable(function_or_name):
        expected_function_name = function_or_name.__qualname__ if PY_311_OR_ABOVE else function_or_name.__name__
    else:
        expected_function_name = function_or_name

    location_ids = sample.location_id[:1] if leaf_only else sample.location_id
    for location_id in location_ids:
        location = pprof_utils.get_location_with_id(profile, location_id)
        if location.line:
            function = pprof_utils.get_function_with_id(profile, location.line[0].function_id)
            actual_function_name = profile.string_table[function.name]
            if actual_function_name == expected_function_name:
                return True
    return False


def get_tracemalloc_stats_per_func(
    stats: Sequence[Statistic], funcs: Sequence[Callable[..., object]]
) -> tuple[dict[str, int], dict[str, int]]:
    source_to_func: dict[str, str] = {}

    for f in funcs:
        file = inspect.getsourcefile(f)
        line = inspect.getsourcelines(f)[1] + 1
        source_to_func[str(file) + str(line)] = f.__name__

    actual_sizes: dict[str, int] = {}
    actual_counts: dict[str, int] = {}
    for stat in stats:
        frame = stat.traceback[0]
        key = frame.filename + str(frame.lineno)
        if key in source_to_func:
            func_name = source_to_func[key]
            actual_sizes[func_name] = stat.size
            actual_counts[func_name] = stat.count
    return actual_sizes, actual_counts


@pytest.mark.skip(reason="too slow, non-deterministic")
@pytest.mark.subprocess(
    env=dict(
        # Turn off other profilers so that we're just testing memalloc
        DD_PROFILING_STACK_ENABLED="false",
        DD_PROFILING_LOCK_ENABLED="false",
        # Upload a lot, since rotating out memalloc profiler state can race with profiling
        DD_PROFILING_UPLOAD_INTERVAL="1",
    ),
)
def test_memalloc_data_race_regression() -> None:
    import gc
    import threading
    import time

    from ddtrace.profiling.profiler import Profiler

    gc.enable()
    # This threshold is controls when garbage collection is triggered. The
    # threshold is on the count of live allocations, which is checked when doing
    # a new allocation. This test is ultimately trying to get the allocation of
    # frame objects during the memory profiler's traceback function to trigger
    # garbage collection. We want a lower threshold to improve the odds that
    # this happens.
    gc.set_threshold(100)

    class Thing:
        def __init__(self) -> None:
            # Self reference so this gets deallocated in GC vs via refcount
            self.ref = self

        def __del__(self) -> None:
            # Force GIL yield,  so if/when memalloc triggers GC, this is
            # deallocated, releasing GIL while memalloc is sampling and allowing
            # something else to run and possibly modify memalloc's internal
            # state concurrently
            time.sleep(0)

    def do_alloc() -> Callable[[], Thing]:
        def f() -> Thing:
            return Thing()

        return f

    def lotsa_allocs(ev: threading.Event) -> None:
        while not ev.is_set():
            f = do_alloc()
            f()
            time.sleep(0.01)

    p = Profiler()
    p.start()

    threads: list[threading.Thread] = []
    ev = threading.Event()
    for i in range(4):
        t = threading.Thread(target=lotsa_allocs, args=(ev,))
        t.start()
        threads.append(t)

    # Arbitrary sleep. This typically crashes in about a minute.
    # But for local development, either let it run way longer or
    # figure out sanitizer instrumentation
    time.sleep(120)

    p.stop()

    ev.set()
    for t in threads:
        t.join()


@pytest.mark.skip(reason="This test makes the CI timeout. Skipping it to unblock PRs.")
@pytest.mark.parametrize("sample_interval", (256, 512, 1024))
def test_memory_collector_allocation_accuracy_with_tracemalloc(sample_interval: int, tmp_path: Path) -> None:
    import tracemalloc

    test_name = f"test_memory_collector_allocation_accuracy_with_tracemalloc_{sample_interval}"
    output_filename = _setup_profiling_prelude(tmp_path, test_name)

    old = os.environ.get("_DD_MEMALLOC_DEBUG_RNG_SEED")
    os.environ["_DD_MEMALLOC_DEBUG_RNG_SEED"] = "42"

    mc = memalloc.MemoryCollector(heap_sample_size=sample_interval)

    try:
        with mc:
            tracemalloc.start()

            junk = []
            for i in range(1000):
                size = 256
                junk.append(one(size))
                junk.append(two(2 * size))
                junk.append(three(3 * size))
                junk.append(four(4 * size))

            stats: list[Statistic] = tracemalloc.take_snapshot().statistics("traceback")
            tracemalloc.stop()

            del junk

            profile = mc.snapshot_and_parse_pprof(output_filename)

    finally:
        if old is not None:
            os.environ["_DD_MEMALLOC_DEBUG_RNG_SEED"] = old
        else:
            if "_DD_MEMALLOC_DEBUG_RNG_SEED" in os.environ:
                del os.environ["_DD_MEMALLOC_DEBUG_RNG_SEED"]

    # Get sample type indices
    heap_space_idx = pprof_utils.get_sample_type_index(profile, "heap-space")
    heap_live_samples_idx = pprof_utils.get_sample_type_index(profile, "heap-live-samples")
    alloc_space_idx = pprof_utils.get_sample_type_index(profile, "alloc-space")
    alloc_count_idx = pprof_utils.get_sample_type_index(profile, "alloc-samples")

    # Assert that required sample types exist
    assert heap_space_idx >= 0, "heap-space sample type not found in profile"
    assert heap_live_samples_idx >= 0, "heap-live-samples sample type not found in profile"
    assert alloc_space_idx >= 0, "alloc-space sample type not found in profile"
    assert alloc_count_idx >= 0, "alloc-samples sample type not found in profile"

    # Get allocation samples (freed) - these have alloc-space > 0 and heap-space == 0
    allocation_samples = [s for s in profile.sample if s.value[alloc_space_idx] > 0 and s.value[heap_space_idx] == 0]
    # Get heap samples (live) - these have heap-space > 0
    heap_samples = [s for s in profile.sample if s.value[heap_space_idx] > 0]

    print(f"Total samples: {len(profile.sample)}")
    print(f"Allocation samples (alloc-space>0, heap-space=0): {len(allocation_samples)}")
    print(f"Heap samples (heap-space>0): {len(heap_samples)}")

    assert len(allocation_samples) > 0, "Should have captured allocation samples after deletion"

    # Verify that live heap samples also have heap-live-samples > 0
    for sample in heap_samples:
        assert sample.value[heap_live_samples_idx] > 0, (
            f"Live heap sample should have heap-live-samples > 0, got {sample.value[heap_live_samples_idx]}"
        )

    total_allocation_count = 0
    for sample in allocation_samples:
        assert sample.value[alloc_space_idx] > 0, f"Invalid allocation sample size: {sample.value[alloc_space_idx]}"
        assert sample.value[alloc_count_idx] > 0, f"Invalid allocation sample count: {sample.value[alloc_count_idx]}"
        assert sample.value[heap_space_idx] == 0, (
            f"Invalid heap-space for freed sample (should be 0): {sample.value[heap_space_idx]}"
        )
        total_allocation_count += sample.value[alloc_count_idx]

    print(f"Total allocation count: {total_allocation_count}")
    assert total_allocation_count >= 1, "Should have captured at least 1 allocation sample"

    actual_sizes, actual_counts = get_tracemalloc_stats_per_func(stats, (one, two, three, four))
    actual_total = sum(actual_sizes.values())
    actual_count_total = sum(actual_counts.values())

    def get_allocation_info_from_profile(
        profile: pprof_pb2.Profile,
        samples: Sequence[pprof_pb2.Sample],
        funcs: Sequence[Union[Callable[..., object], str]],
    ) -> dict[str, HeapInfo]:
        got: dict[str, HeapInfo] = {}
        for sample in samples:
            if sample.value[heap_space_idx] > 0:
                continue

            for location_id in sample.location_id:
                location = pprof_utils.get_location_with_id(profile, location_id)
                if location.line:
                    function = pprof_utils.get_function_with_id(profile, location.line[0].function_id)
                    func = profile.string_table[function.name]
                    if func in funcs:
                        v = got.get(func, HeapInfo(0, 0))
                        v.count += sample.value[alloc_count_idx]
                        v.size += sample.value[alloc_space_idx]
                        got[func] = v
                        break
        return got

    sizes = get_allocation_info_from_profile(profile, allocation_samples, ("one", "two", "three", "four"))

    total = sum(v.size for v in sizes.values())
    total_count = sum(v.count for v in sizes.values())

    print(f"observed total: {total} actual total: {actual_total} error: {abs(total - actual_total) / actual_total}")
    assert abs(1 - total / actual_total) <= 0.20

    count_error = abs(total_count - actual_count_total) / actual_count_total
    print(f"observed count total: {total_count} actual count total: {actual_count_total} error: {count_error}")
    # Commenting out the total count assertions because we still have more work to do on this.
    # Our reported counts differed from the actual count by more than we expected, while the reported sizes
    # are accurate. Our counts seem to be consistently lower than expected for the sample intervals we're testing.
    # We'll need to double-check our count scaling before making assertions about the actual values
    # assert abs(1 - total_count / actual_count_total) <= 0.30

    print("func\tcount\tsize\tactual_size\tactual_count\trel_size\tactual_rel_size\trel_count\tactual_rel_count")
    for func in ("one", "two", "three", "four"):
        got = sizes[func]
        actual_size = actual_sizes[func]
        actual_count = actual_counts[func]

        rel_size = got.size / total
        actual_rel_size = actual_size / actual_total

        rel_count = got.count / total_count
        actual_rel_count = actual_count / actual_count_total

        print(
            f"{func}\t{got.count}\t{got.size}\t{actual_size}\t{actual_count}\t"
            f"{rel_size:.3f}\t{actual_rel_size:.3f}\t{rel_count:.3f}\t{actual_rel_count:.3f}"
        )

        assert abs(rel_size - actual_rel_size) < 0.10
        assert abs(rel_count - actual_rel_count) < 0.15

    print(f"Successfully validated allocation sampling accuracy for sample_interval={sample_interval}")
    print(f"Captured {len(allocation_samples)} allocation samples representing {total_allocation_count} allocations")


def test_memory_collector_allocation_tracking_across_snapshots(tmp_path: Path) -> None:
    output_filename = _setup_profiling_prelude(tmp_path, "test_memory_collector_allocation_tracking_across_snapshots")

    mc = memalloc.MemoryCollector(heap_sample_size=64)

    with mc:
        data_to_free = []
        for _ in range(10):
            data_to_free.append(one(256))

        data_to_keep = []
        for _ in range(10):
            data_to_keep.append(two(512))

        del data_to_free

        profile = mc.snapshot_and_parse_pprof(output_filename)

        # Get sample type indices
        heap_space_idx = pprof_utils.get_sample_type_index(profile, "heap-space")
        alloc_space_idx = pprof_utils.get_sample_type_index(profile, "alloc-space")
        alloc_count_idx = pprof_utils.get_sample_type_index(profile, "alloc-samples")

        # Assert that required sample types exist
        assert heap_space_idx >= 0, "heap-space sample type not found in profile"
        assert alloc_space_idx >= 0, "alloc-space sample type not found in profile"
        assert alloc_count_idx >= 0, "alloc-samples sample type not found in profile"

        # The process-wide exporter can include previously reported live samples alongside new allocations.
        has_new_allocations = any(sample.value[alloc_space_idx] > 0 for sample in profile.sample)
        assert has_new_allocations, "Initial snapshot should include new allocations"

        # Get freed samples (alloc-space > 0, heap-space == 0)
        freed_samples = [s for s in profile.sample if s.value[alloc_space_idx] > 0 and s.value[heap_space_idx] == 0]
        # Get live samples (heap-space > 0)
        live_samples = [s for s in profile.sample if s.value[heap_space_idx] > 0]

        assert len(freed_samples) > 0, "Should have some freed samples after deletion"

        assert len(live_samples) > 0, "Should have some live samples"

        _assert_valid_memory_samples(profile, heap_space_idx, alloc_space_idx, alloc_count_idx)

        one_freed_samples = [sample for sample in freed_samples if has_function_in_profile_sample(profile, sample, one)]

        assert len(one_freed_samples) > 0, "Should have freed samples from function 'one'"
        one_freed_samples_valid = all(
            sample.value[heap_space_idx] == 0 and sample.value[alloc_space_idx] > 0 for sample in one_freed_samples
        )
        assert one_freed_samples_valid, (
            "Freed samples from function 'one' should have heap-space == 0 and alloc-space > 0"
        )

        two_live_samples = [sample for sample in live_samples if has_function_in_profile_sample(profile, sample, two)]

        assert len(two_live_samples) > 0, "Should have live samples from function 'two'"
        two_live_samples_valid = all(
            sample.value[heap_space_idx] > 0 and sample.value[alloc_space_idx] > 0 for sample in two_live_samples
        )
        assert two_live_samples_valid, "Live samples from function 'two' should have heap-space > 0 and alloc-space > 0"

        del data_to_keep


def test_memory_collector_python_interface_with_allocation_tracking(tmp_path: Path) -> None:
    output_filename = _setup_profiling_prelude(
        tmp_path, "test_memory_collector_python_interface_with_allocation_tracking"
    )

    mc = memalloc.MemoryCollector(heap_sample_size=32)

    with mc:
        first_batch: list[Union[tuple[None, ...], bytearray]] = []
        for _ in range(20):
            first_batch.append(one(256))

        # We're taking a snapshot here to ensure that in the next snapshot, we don't see any "one" allocations
        mc.snapshot_and_parse_pprof(output_filename)

        second_batch: list[Union[tuple[None, ...], bytearray]] = []
        for _ in range(15):
            second_batch.append(two(512))

        del first_batch

        # Force a full GC collection to clear CPython's internal free lists
        # (tuple, float, list, dict, etc.).  On Python < 3.13, calling
        # bytearray(256) inside one() goes through _PyObject_MakeTpCall,
        # which creates a temporary 1-element args tuple (256,).  When that
        # tuple's refcount drops to zero, tupledealloc caches it in the
        # tuple free list WITHOUT calling PyObject_Free, so the profiler's
        # memalloc_free hook is never triggered and the allocation stays
        # tracked as "live" in allocs_m even though the Python object is
        # logically dead.  gc.collect(generation=2) calls clear_freelists()
        # -> _PyTuple_ClearFreeList() -> PyObject_GC_Del() -> PyObject_Free(),
        # which properly fires memalloc_free -> untrack and removes these
        # ghost entries.
        gc.collect()

        final_profile = mc.snapshot_and_parse_pprof(output_filename)

        assert len(final_profile.sample) > 0, "Final snapshot should have samples"

        # Get sample type indices
        heap_space_idx = pprof_utils.get_sample_type_index(final_profile, "heap-space")
        alloc_space_idx = pprof_utils.get_sample_type_index(final_profile, "alloc-space")
        alloc_count_idx = pprof_utils.get_sample_type_index(final_profile, "alloc-samples")

        # Assert that required sample types exist in the profile
        assert heap_space_idx >= 0, "heap-space sample type not found in profile"
        assert alloc_space_idx >= 0, "alloc-space sample type not found in profile"
        assert alloc_count_idx >= 0, "alloc-samples sample type not found in profile"

        _assert_valid_memory_samples(final_profile, heap_space_idx, alloc_space_idx, alloc_count_idx)

        # Get live samples (heap-space > 0)
        live_samples = [s for s in final_profile.sample if s.value[heap_space_idx] > 0]

        # Check that we have no significant live samples from one() (they were freed).
        # Small residual allocations may remain due to CPython internal caching (type caches, inline
        # bytecode caches, descriptor objects, etc.) that are allocated while one() is on the call
        # stack and not freed by del + gc.collect(). With aggressive sampling (heap_sample_size=32),
        # these are occasionally sampled. We only assert on allocations large enough to be the actual
        # one() result object (bytearray(256) on < 3.13 or (None,)*256 ~= 2096 bytes on 3.13+).
        # Python code that runs while one() is on the stack (GC finalizers, gc or sys.monitoring
        # callbacks) can also keep allocations of any size alive, so only count samples whose
        # innermost frame is one(), where its result object is allocated.
        min_alloc_size = ONE_RESULT_MIN_ALLOC_SIZE
        one_samples_in_final = [
            sample
            for sample in live_samples
            if has_function_in_profile_sample(final_profile, sample, one, leaf_only=True)
            and sample.value[heap_space_idx] >= min_alloc_size
        ]

        assert len(one_samples_in_final) == 0, (
            f"Should have no live samples with 'one' in traceback in final_samples, got {len(one_samples_in_final)}"
        )

        # Check that we have live samples from function 'two'
        batch_two_live_samples = [
            sample for sample in live_samples if has_function_in_profile_sample(final_profile, sample, two)
        ]

        assert len(batch_two_live_samples) > 0, (
            f"Should have live samples from batch two, got {len(batch_two_live_samples)}"
        )
        batch_two_valid = all(
            sample.value[heap_space_idx] > 0 and sample.value[alloc_space_idx] >= 0 for sample in batch_two_live_samples
        )
        assert batch_two_valid, "Batch two samples should have heap-space > 0 and alloc-space >= 0"

        del second_batch


def test_memory_collector_python_interface_with_allocation_tracking_no_deletion(tmp_path: Path) -> None:
    output_filename = _setup_profiling_prelude(
        tmp_path, "test_memory_collector_python_interface_with_allocation_tracking_no_deletion"
    )

    mc = memalloc.MemoryCollector(heap_sample_size=32)

    with mc:
        # Take initial snapshot to reset allocation tracking (may have no samples)
        mc.snapshot_and_parse_pprof(output_filename, assert_samples=False)

        first_batch: list[Union[tuple[None, ...], bytearray]] = []
        for _ in range(20):
            first_batch.append(one(256))

        after_first_batch_profile = mc.snapshot_and_parse_pprof(output_filename)

        second_batch: list[Union[tuple[None, ...], bytearray]] = []
        for _ in range(15):
            second_batch.append(two(512))

        final_profile = mc.snapshot_and_parse_pprof(output_filename)

        # After initial snapshot, allocation tracking resets
        # So after_first_batch should have samples from the 20 allocations since last snapshot
        after_first_batch_count = len(after_first_batch_profile.sample)
        final_count = len(final_profile.sample)

        assert after_first_batch_count > 0, (
            f"Should have samples from first batch allocations. Got {after_first_batch_count}"
        )
        assert final_count > 0, f"Final snapshot should have samples. Got {final_count}"

        # Get sample type indices
        heap_space_idx = pprof_utils.get_sample_type_index(final_profile, "heap-space")
        alloc_space_idx = pprof_utils.get_sample_type_index(final_profile, "alloc-space")
        alloc_count_idx = pprof_utils.get_sample_type_index(final_profile, "alloc-samples")

        # Assert that required sample types exist
        assert heap_space_idx >= 0, "heap-space sample type not found in profile"
        assert alloc_space_idx >= 0, "alloc-space sample type not found in profile"
        assert alloc_count_idx >= 0, "alloc-samples sample type not found in profile"

        # Since no objects were deleted, heap samples should accumulate (first_batch + second_batch)
        # Count heap samples in both profiles
        after_first_heap_samples = [s for s in after_first_batch_profile.sample if s.value[heap_space_idx] > 0]
        final_heap_samples = [s for s in final_profile.sample if s.value[heap_space_idx] > 0]

        assert len(final_heap_samples) > len(after_first_heap_samples), (
            f"Final should have more heap samples than after first batch (nothing deleted). "
            f"Got final={len(final_heap_samples)}, after_first={len(after_first_heap_samples)}"
        )

        _assert_valid_memory_samples(final_profile, heap_space_idx, alloc_space_idx, alloc_count_idx)

        # Get live samples (heap-space > 0)
        live_samples = [s for s in final_profile.sample if s.value[heap_space_idx] > 0]

        batch_one_live_samples = [
            sample for sample in live_samples if has_function_in_profile_sample(final_profile, sample, one)
        ]

        batch_two_live_samples = [
            sample for sample in live_samples if has_function_in_profile_sample(final_profile, sample, two)
        ]

        assert len(batch_one_live_samples) > 0, (
            f"Should have live samples from batch one, got {len(batch_one_live_samples)}"
        )
        assert len(batch_two_live_samples) > 0, (
            f"Should have live samples from batch two, got {len(batch_two_live_samples)}"
        )

        # batch_one samples were reported in first snapshot, so alloc-space should be 0 in later snapshots
        # batch_two samples are new allocations, so alloc-space should be > 0
        batch_one_valid = all(
            sample.value[heap_space_idx] > 0 and sample.value[alloc_space_idx] == 0 for sample in batch_one_live_samples
        )
        assert batch_one_valid, "Batch one samples should have heap-space > 0 and alloc-space == 0 (already reported)"

        batch_two_valid = all(
            sample.value[heap_space_idx] > 0 and sample.value[alloc_space_idx] > 0 for sample in batch_two_live_samples
        )
        assert batch_two_valid, "Batch two samples should have heap-space > 0 and alloc-space > 0 (new allocations)"

        del first_batch
        del second_batch


def test_heap_live_samples_drops_after_free(tmp_path: Path) -> None:
    """Verify heap-live-samples disappear from a stack after its objects are freed."""
    output_filename = _setup_profiling_prelude(tmp_path, "test_heap_live_samples_drops_after_free")

    mc = memalloc.MemoryCollector(heap_sample_size=32)

    with mc:
        # Allocate objects via 'one' and 'two', keep them alive
        batch_one: list[Union[tuple[None, ...], bytearray]] = []
        for _ in range(30):
            batch_one.append(one(256))

        batch_two: list[Union[tuple[None, ...], bytearray]] = []
        for _ in range(30):
            batch_two.append(two(512))

        profile_before = mc.snapshot_and_parse_pprof(output_filename)

        heap_space_idx = pprof_utils.get_sample_type_index(profile_before, "heap-space")
        heap_live_idx = pprof_utils.get_sample_type_index(profile_before, "heap-live-samples")
        assert heap_space_idx >= 0
        assert heap_live_idx >= 0

        # Both 'one' and 'two' should have live samples
        live_before = [s for s in profile_before.sample if s.value[heap_space_idx] > 0]
        one_live_before = [s for s in live_before if has_function_in_profile_sample(profile_before, s, one)]
        two_live_before = [s for s in live_before if has_function_in_profile_sample(profile_before, s, two)]

        assert len(one_live_before) > 0, "Expected live samples from 'one' before free"
        assert len(two_live_before) > 0, "Expected live samples from 'two' before free"

        # Verify heap-live-samples > 0 for all live entries
        for s in live_before:
            assert s.value[heap_live_idx] > 0, "Live sample should have heap-live-samples > 0"

        # Free batch_one, keep batch_two
        del batch_one
        gc.collect()

        profile_after = mc.snapshot_and_parse_pprof(output_filename)

        heap_space_idx = pprof_utils.get_sample_type_index(profile_after, "heap-space")
        heap_live_idx = pprof_utils.get_sample_type_index(profile_after, "heap-live-samples")

        live_after = [s for s in profile_after.sample if s.value[heap_space_idx] > 0]

        # 'one' should have no significant live samples (freed). See
        # test_memory_collector_python_interface_with_allocation_tracking for why only large samples
        # with one() as the innermost frame count.
        min_alloc_size = ONE_RESULT_MIN_ALLOC_SIZE
        one_live_after = [
            s
            for s in live_after
            if has_function_in_profile_sample(profile_after, s, one, leaf_only=True)
            and s.value[heap_space_idx] >= min_alloc_size
        ]
        assert len(one_live_after) == 0, (
            f"Expected no significant live samples from 'one' after free, got {len(one_live_after)}"
        )

        # 'two' should still have live samples with heap-live-samples > 0
        two_live_after = [s for s in live_after if has_function_in_profile_sample(profile_after, s, two)]
        assert len(two_live_after) > 0, "Expected live samples from 'two' to persist after freeing 'one'"
        for s in two_live_after:
            assert s.value[heap_live_idx] > 0, "Surviving live sample should have heap-live-samples > 0"

        del batch_two


def test_heap_live_samples_aggregate_accuracy(tmp_path: Path) -> None:
    """Verify the sum of heap-live-samples is a reasonable estimate of actual live object count.

    With a small sampling interval and many allocations, the aggregate heap-live-samples
    should approximate the real number of live objects within a tolerance.
    """
    output_filename = _setup_profiling_prelude(tmp_path, "test_heap_live_samples_aggregate_accuracy")

    sample_interval = 64
    num_objects = 500
    object_size = 256
    mc = memalloc.MemoryCollector(heap_sample_size=sample_interval)

    with mc:
        # Allocate a known number of objects, all kept alive
        live_objects: list[Union[tuple[None, ...], bytearray]] = []
        for _ in range(num_objects):
            live_objects.append(one(object_size))

        profile = mc.snapshot_and_parse_pprof(output_filename)

        heap_space_idx = pprof_utils.get_sample_type_index(profile, "heap-space")
        heap_live_idx = pprof_utils.get_sample_type_index(profile, "heap-live-samples")
        assert heap_space_idx >= 0
        assert heap_live_idx >= 0

        # Sum heap-live-samples across all live entries attributed to 'one'
        live_samples = [s for s in profile.sample if s.value[heap_space_idx] > 0]
        one_live_samples = [s for s in live_samples if has_function_in_profile_sample(profile, s, one)]

        assert len(one_live_samples) > 0, "Expected live samples from 'one'"

        total_heap_live_count = sum(s.value[heap_live_idx] for s in one_live_samples)

        print(f"Actual live objects: {num_objects}")
        print(f"Reported heap-live-samples: {total_heap_live_count}")
        print(f"Count ratio: {total_heap_live_count / num_objects:.2f}")

        # The aggregate should be close to the actual count of live allocations: the Horvitz-Thompson
        # weight w = 1/(1-(1-1/R)^S), rounded stochastically, makes it unbiased. The tuple is one
        # allocation, while bytearray(size) allocates the object and its buffer; the object is smaller
        # than R, so its weight (about 1.7) adds the most noise, a standard deviation of about 2%.
        assert total_heap_live_count > 0, "heap-live-samples aggregate should be > 0"
        live_allocations = num_objects if PY_313_OR_ABOVE else 2 * num_objects
        ratio = total_heap_live_count / live_allocations
        assert 0.8 <= ratio <= 1.2, (
            f"heap-live-samples aggregate ({total_heap_live_count}) should be within 20% of "
            f"actual count ({live_allocations}), got ratio={ratio:.2f}"
        )

        del live_objects


# The sampling-sequence tests below allocate once from each of _PROBE_SITE_COUNT functions and
# compare which of them got sampled. Each allocation is about R * ln(2) bytes, so it is sampled with
# probability about 1/2, and two independent samplers pick the same set of sites with probability
# about 2**-64. The sample size is large relative to the bytes the test harness allocates around
# the probe (e.g. in fork hooks), so a sampler that replays another one's sequence picks the same set.
_PROBE_SITE_COUNT = 64
_PROBE_HEAP_SAMPLE_SIZE = 256 * 1024
_PROBE_ALLOC_SIZE = int(_PROBE_HEAP_SAMPLE_SIZE * math.log(2))


def _probe_alloc(size: int) -> bytes:
    return bytes(size)


def _make_probe_sites() -> list[Callable[[int], bytes]]:
    """Return copies of _probe_alloc named _probe_alloc_<index>, so a profile tells which ones were sampled."""
    sites: list[Callable[[int], bytes]] = []
    for index in range(_PROBE_SITE_COUNT):
        name = f"_probe_alloc_{index}"
        if PY_311_OR_ABOVE:
            # co_qualname exists on 3.11+; the lint venv stubs are 3.10.
            code = _probe_alloc.__code__.replace(co_name=name, co_qualname=name)  # type: ignore[call-arg]
        else:
            code = _probe_alloc.__code__.replace(co_name=name)
        sites.append(cast(Callable[[int], bytes], FunctionType(code, _probe_alloc.__globals__, name)))
    return sites


def _sampled_probe_sites(
    mc: memalloc.MemoryCollector, sites: Sequence[Callable[[int], bytes]], output_filename: str
) -> list[int]:
    """Allocate once from every probe site and return the indices of the sites that were sampled."""
    held = [site(_PROBE_ALLOC_SIZE) for site in sites]
    profile = mc.snapshot_and_parse_pprof(output_filename, assert_samples=False)
    del held
    function_names = {
        pprof_utils.get_location_from_id(profile, location_id).function_name
        for sample in profile.sample
        for location_id in sample.location_id
    }
    return [index for index in range(len(sites)) if f"_probe_alloc_{index}" in function_names]


def test_memalloc_collectors_sample_independently(tmp_path: Path) -> None:
    """Two collectors started with the same heap sample size must not sample the same allocations."""
    output_filename = _setup_profiling_prelude(tmp_path, "test_memalloc_collectors_sample_independently")
    sites = _make_probe_sites()
    runs: list[list[int]] = []
    for _ in range(2):
        with memalloc.MemoryCollector(heap_sample_size=_PROBE_HEAP_SAMPLE_SIZE) as mc:
            runs.append(_sampled_probe_sites(mc, sites, output_filename))

    first, other = runs
    assert first, "The first collector sampled no probe allocation"
    assert first != other, f"Both collectors sampled the same probe allocations: {first}"


@pytest.mark.subprocess(err=None)
def test_memalloc_forked_processes_sample_independently() -> None:
    """Forked children must not replay each other's allocation-sampling sequence."""
    import json
    import os
    import tempfile
    import traceback
    import warnings

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector import memalloc
    from tests.profiling.collector.test_memalloc import _PROBE_HEAP_SAMPLE_SIZE
    from tests.profiling.collector.test_memalloc import _make_probe_sites
    from tests.profiling.collector.test_memalloc import _sampled_probe_sites

    pprof_prefix = os.path.join(tempfile.mkdtemp(), "test_memalloc_forked_processes_sample_independently")
    ddup.config(service="test_memalloc_forked_processes_sample_independently", output_filename=pprof_prefix)
    ddup.start()
    sites = _make_probe_sites()

    # On Python 3.12+ the parent warns about forking while multi-threaded. Formatting the warning
    # allocates enough between the two forks to make the parent take a sample, which would start the
    # children at different points of a shared sequence and hide the replay this test checks.
    warnings.simplefilter("ignore", DeprecationWarning)
    children: list[tuple[int, int]] = []
    with memalloc.MemoryCollector(heap_sample_size=_PROBE_HEAP_SAMPLE_SIZE) as mc:
        for _ in range(2):
            read_fd, write_fd = os.pipe()
            pid = os.fork()
            if pid == 0:
                exit_code = 1
                try:
                    os.close(read_fd)
                    sampled = _sampled_probe_sites(mc, sites, pprof_prefix + "." + str(os.getpid()))
                    os.write(write_fd, json.dumps(sampled).encode())
                    exit_code = 0
                except BaseException:
                    traceback.print_exc()
                finally:
                    os._exit(exit_code)
            os.close(write_fd)
            children.append((pid, read_fd))

    children_sampled: list[list[int]] = []
    for pid, read_fd in children:
        with os.fdopen(read_fd, "rb") as pipe:
            output = pipe.read()
        _, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0, "A forked child failed, see its traceback above"
        children_sampled.append(json.loads(output))

    first_child, second_child = children_sampled
    assert first_child, "The first child sampled no probe allocation"
    assert first_child != second_child, f"Both forked children sampled the same probe allocations: {first_child}"


def test_memalloc_sampling_rate_matches_heap_sample_size(tmp_path: Path) -> None:
    """Each allocated byte is sampled with probability 1 / heap_sample_size."""
    output_filename = _setup_profiling_prelude(tmp_path, "test_memalloc_sampling_rate_matches_heap_sample_size")

    heap_sample_size = 4096
    alloc_size = heap_sample_size
    alloc_count = 2000
    with memalloc.MemoryCollector(heap_sample_size=heap_sample_size) as mc:
        held = [_probe_alloc(alloc_size) for _ in range(alloc_count)]
        profile = mc.snapshot_and_parse_pprof(output_filename)
    del held

    # Samples with the same stack are merged, so count them through heap-live-samples: each sample's
    # weight is 1/p, with p the sampling probability for its size, so the sum estimates alloc_count.
    # If allocations were sampled at a different rate than p, the sum would be off by that ratio.
    heap_live_idx = pprof_utils.get_sample_type_index(profile, "heap-live-samples")
    heap_samples = pprof_utils.get_samples_with_value_type(profile, "heap-space")
    estimated = sum(
        sample.value[heap_live_idx]
        for sample in pprof_utils.get_samples_with_function(profile, heap_samples, "_probe_alloc")
    )
    # An allocation of about heap_sample_size bytes is sampled with p ~= 1 - 1/e and weighted 1 or 2, so the
    # standard deviation is about 38, and this is a margin of about 8 deviations.
    assert 0.85 * alloc_count <= estimated <= 1.15 * alloc_count, (
        f"Expected about {alloc_count} allocations, got {estimated}"
    )


def test_memory_collector_exception_handling(tmp_path: Path) -> None:
    output_filename = _setup_profiling_prelude(tmp_path, "test_memory_collector_exception_handling")

    mc = memalloc.MemoryCollector(heap_sample_size=256)

    with pytest.raises(ValueError):
        with mc:
            _allocate_1k()
            profile = mc.snapshot_and_parse_pprof(output_filename)
            assert profile is not None
            raise ValueError("Test exception")

    with mc:  # type: ignore[unreachable]
        _allocate_1k()
        profile = mc.snapshot_and_parse_pprof(output_filename)
        assert profile is not None


@pytest.mark.subprocess(env=dict(DD_PROFILING_HEAP_SAMPLE_SIZE="1"))
def test_memalloc_ignores_internal_utf8_conversion_errors() -> None:
    from ddtrace.profiling.collector import _memalloc
    from tests.profiling.collector.test_memalloc import _allocate_with_lone_surrogate_filename

    _memalloc.start(64, 1, False)
    try:
        # This intentionally triggers PyUnicode_AsUTF8AndSize() failure in
        # memalloc frame serialization. The test passes if the subprocess
        # exits cleanly (no leaked internal profiler exception).
        _allocate_with_lone_surrogate_filename()
    finally:
        _memalloc.stop()


_OPERATOR_NEW_FAILURE_SHIM_SOURCE = """
#include <cstdlib>
#include <new>

// Only fail allocations of at least this size: they cover the traceback and sample buffers, but not
// a heap-tracker map node, so the uncaught map insert is never the one that fails.
static const std::size_t min_failing_size = 64;
static bool operator_new_fails = false;
static int operator_new_failures = 0;

extern "C" void set_operator_new_fails(int fails) { operator_new_fails = fails != 0; }
extern "C" int get_operator_new_failures() { return operator_new_failures; }

void* operator new(std::size_t size)
{
    if (operator_new_fails && size >= min_failing_size) {
        ++operator_new_failures;
        throw std::bad_alloc();
    }
    if (void* ptr = std::malloc(size == 0 ? 1 : size)) {
        return ptr;
    }
    throw std::bad_alloc();
}
"""


def _compile_operator_new_failure_shim(tmp_path: Path) -> Path:
    source = tmp_path / "operator_new_shim.cpp"
    shim = tmp_path / "operator_new_shim.so"
    source.write_text(_OPERATOR_NEW_FAILURE_SHIM_SOURCE)
    compiled = subprocess.run(
        ["g++", "-shared", "-fPIC", "-O1", "-o", str(shim), str(source)], capture_output=True, text=True, timeout=120
    )
    if compiled.returncode != 0:
        pytest.fail(f"Could not compile the operator new shim: {compiled.stderr}")
    return shim


def _heap_tracker_failed_drops(pprof_prefix: str, pid: int) -> int:
    """Read heap_tracker_failed_drops from the newest internal metadata a child process uploaded."""
    files = pprof_utils.get_internal_metadata_files(f"{pprof_prefix}.{pid}")
    if not files:
        pytest.fail(f"No internal metadata was uploaded under {pprof_prefix}")
    with open(files[-1]) as fp:
        return int(json.load(fp)["heap_tracker_failed_drops"])


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="LD_PRELOAD operator new shim is Linux only")
@pytest.mark.skipif(not shutil.which("g++"), reason="g++ required to compile the operator new shim")
def test_memalloc_survives_bad_alloc_in_allocator_hook(tmp_path: Path, python_process: PythonProcess) -> None:
    shim = _compile_operator_new_failure_shim(tmp_path)

    pprof_prefix = str(tmp_path / "profile")
    code = """
import ctypes
import os

from ddtrace.internal.datadog.profiling import ddup
from ddtrace.profiling.collector import _memalloc

ddup.config(service="test", output_filename=os.environ["PPROF_PREFIX"])
ddup.start()
shim = ctypes.CDLL(os.environ["LD_PRELOAD"])
_memalloc.start(64, 1, False)
shim.set_operator_new_fails(1)
objects = [object() for _ in range(100)]
shim.set_operator_new_fails(0)
_memalloc.heap()  # export the heap tracker's stats
_memalloc.stop()
ddup.upload()
print(shim.get_operator_new_failures(), len(objects))
"""
    result = python_process(code, env={**os.environ, "LD_PRELOAD": str(shim), "PPROF_PREFIX": pprof_prefix})

    result.check_returncode()
    failures, allocated = map(int, result.stdout.split())
    assert failures > 0, "The heap tracker never called operator new while it was failing"
    assert allocated == 100
    # Each failed sample attempt is abandoned and counted once.
    assert _heap_tracker_failed_drops(pprof_prefix, result.pid) == failures


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="LD_PRELOAD operator new shim is Linux only")
@pytest.mark.skipif(not shutil.which("g++"), reason="g++ required to compile the operator new shim")
def test_memalloc_resets_sampling_after_bad_alloc(tmp_path: Path, python_process: PythonProcess) -> None:
    shim = _compile_operator_new_failure_shim(tmp_path)

    # Each 1 MiB allocation crosses the 256 KiB sampling threshold, and building its sample fails.
    # The small objects that follow add up to far less than the threshold, so they are only sampled
    # if a failed sample leaves the sampler armed.
    pprof_prefix = str(tmp_path / "profile")
    code = """
import ctypes
import os

from ddtrace.internal.datadog.profiling import ddup
from ddtrace.profiling.collector import _memalloc

ddup.config(service="test", output_filename=os.environ["PPROF_PREFIX"])
ddup.start()
shim = ctypes.CDLL(os.environ["LD_PRELOAD"])
_memalloc.start(64, 256 * 1024, False)
shim.set_operator_new_fails(1)
large = [bytes(1 << 20) for _ in range(8)]
small = [object() for _ in range(2000)]
shim.set_operator_new_fails(0)
_memalloc.heap()  # export the heap tracker's stats
_memalloc.stop()
ddup.upload()
print(shim.get_operator_new_failures())
"""
    result = python_process(code, env={**os.environ, "LD_PRELOAD": str(shim), "PPROF_PREFIX": pprof_prefix})

    result.check_returncode()
    failures = int(result.stdout)
    assert 0 < failures < 200, f"{failures} sample attempts failed for 8 large and 2000 small allocations"
    assert _heap_tracker_failed_drops(pprof_prefix, result.pid) == failures


def test_memory_collector_allocation_during_shutdown() -> None:
    """Test that verifies that when _memalloc.stop() is called while allocations are still
    happening in another thread, the shutdown process completes without deadlocks or crashes.
    """
    import time

    from ddtrace.profiling.collector import _memalloc

    _memalloc.start(32, 512, False)

    shutdown_event = threading.Event()
    allocation_thread = None

    def allocate_continuously() -> None:
        while not shutdown_event.is_set():
            data = [0] * 100
            del data
            time.sleep(0.001)

    try:
        allocation_thread = threading.Thread(target=allocate_continuously)
        allocation_thread.start()

        time.sleep(0.1)

        _memalloc.stop()

    finally:
        shutdown_event.set()
        if allocation_thread:
            allocation_thread.join(timeout=1)


@pytest.mark.subprocess(err=None)
def test_m_free_disables_tracking_deterministic() -> None:
    """Deterministic regression for the m_free fix.

    Forcing module collection from Python is unreliable: importlib machinery,
    __spec__, __loader__, and parent-package attributes all hold back-references
    that survive gc.collect(), so m_free never fires through the GC path in a
    unit test context.

    Instead we use _test_invoke_module_free() and _test_m_free_registered(),
    test hooks compiled unconditionally into the extension, to invoke and verify
    the cleanup path directly.
    """
    import pytest

    from ddtrace.profiling.collector import _memalloc

    _memalloc.start(64, 1, False)

    # hooks are active before we invoke module_free.
    _memalloc.heap()  # must not raise

    # Verify that m_free is actually registered in module_def. Calling
    # _test_invoke_module_free() directly tests the cleanup logic but not the
    # registration at line 543 of _memalloc.cpp.
    assert _memalloc._test_m_free_registered(), (
        "module_def.m_free is not set to memalloc_module_free — "
        "the finalizer is not registered and CPython will never call it"
    )

    # Directly invoke the module-free cleanup (same logic CPython calls on
    # module deallocation during interpreter shutdown).
    _memalloc._test_invoke_module_free()

    # Post-condition: memalloc_enabled must be false. The hooks were on top, so they are uninstalled.
    with pytest.raises(RuntimeError, match="not started"):
        _memalloc.heap()

    # Allocations must not crash.
    _ = ["post-free alloc" + str(i) for i in range(500)]


def test_memory_collector_buffer_pool_exhaustion(tmp_path: Path) -> None:
    """Test that the memory collector handles buffer pool exhaustion.
    This test creates multiple threads that simultaneously allocate with very deep
    stack traces, which could potentially exhaust internal buffer pools.
    """
    output_filename = _setup_profiling_prelude(tmp_path, "test_memory_collector_buffer_pool_exhaustion")

    mc = memalloc.MemoryCollector(heap_sample_size=64)

    # Store reference to nested function for later qualname access
    deep_alloc_func = None

    num_threads = 10
    thread_ids: set[int] = set()
    thread_ids_lock = threading.Lock()

    with mc:
        threads: list[threading.Thread] = []
        barrier = threading.Barrier(num_threads)

        def allocate_with_traceback() -> None:
            # Record this thread's ID before waiting
            with thread_ids_lock:
                thread_ids.add(threading.current_thread().ident)  # type: ignore[arg-type]
            barrier.wait()

            def deep_alloc(depth: int) -> Union[tuple[None, ...], bytearray]:
                if depth == 0:
                    return _create_allocation(100)
                return deep_alloc(depth - 1)

            # Capture reference to deep_alloc for later use
            nonlocal deep_alloc_func
            deep_alloc_func = deep_alloc
            # Multiple allocations per thread to make sampling more reliable
            for _ in range(5):
                data = deep_alloc(50)
                del data

        for _ in range(num_threads):
            t = threading.Thread(target=allocate_with_traceback)
            threads.append(t)
            t.start()

        for t in threads:
            t.join()

        profile = mc.snapshot_and_parse_pprof(output_filename)

    # Stop collection before analysing the profile so assertion allocations are not profiled.
    # Get sample type indices
    alloc_count_idx = pprof_utils.get_sample_type_index(profile, "alloc-samples")
    assert alloc_count_idx >= 0, "alloc-samples sample type not found in profile"

    deep_alloc_total_count = 0
    max_stack_depth = 0
    sampled_thread_ids: set[int] = set()

    for sample in profile.sample:
        # Buffer pool test: All samples should have stack frames
        assert len(sample.location_id) > 0, "Buffer pool test: All samples should have stack frames"
        stack_depth = len(sample.location_id)
        max_stack_depth = max(max_stack_depth, stack_depth)

        if deep_alloc_func and has_function_in_profile_sample(profile, sample, deep_alloc_func):
            # Samples with identical stack traces are merged in pprof profiles,
            # so we need to sum the alloc-samples count value
            deep_alloc_total_count += sample.value[alloc_count_idx]
            # Track which threads got sampled
            thread_id_label = pprof_utils.get_label_with_key(profile.string_table, sample, "thread id")
            if thread_id_label is not None:
                sampled_thread_ids.add(thread_id_label.num)

    assert deep_alloc_total_count >= 10, (
        f"Buffer pool test: Expected many allocations from concurrent threads, got {deep_alloc_total_count}"
    )

    # Verify we got samples from all threads
    assert sampled_thread_ids == thread_ids, (
        f"Buffer pool test: Expected samples from all {num_threads} threads, "
        f"but only got samples from {len(sampled_thread_ids)} threads. "
        f"Missing: {thread_ids - sampled_thread_ids}"
    )

    assert max_stack_depth >= 50, (
        f"Buffer pool test: Stack traces should be preserved even under stress (expecting at least 50 frames), "
        f"but max depth was only {max_stack_depth}"
    )


def test_memory_collector_thread_lifecycle(tmp_path: Path) -> None:
    """Test that continuously creates and destroys threads while they perform allocations,
    verifying that the collector can track allocations across changing thread contexts.
    """
    output_filename = _setup_profiling_prelude(tmp_path, "test_memory_collector_thread_lifecycle")

    mc = memalloc.MemoryCollector(heap_sample_size=8)

    with mc:
        threads: list[threading.Thread] = []

        def worker() -> None:
            for i in range(10):
                # On Python 3.14+, increase the allocation size to more reliably
                # trigger sampling. The CPython internal could have optimized
                # small allocations, and/or allocations that are deallocated too
                # quickly.
                if PY_314_OR_ABOVE:
                    data = [i] * 10000000
                else:
                    data = [i] * 100
                del data

        for i in range(20):
            t = threading.Thread(target=worker)
            t.start()
            threads.append(t)

            if i > 5:
                old_thread = threads.pop(0)
                old_thread.join()

        for t in threads:
            t.join()

        profile = mc.snapshot_and_parse_pprof(output_filename)

    # Stop collection before analysing the profile so assertion allocations are not profiled.
    worker_samples = 0
    for sample in profile.sample:
        if has_function_in_profile_sample(profile, sample, worker):
            worker_samples += 1

    assert worker_samples > 0, "Thread lifecycle test: Should capture allocations even as threads are created/destroyed"


def test_start_twice() -> None:
    from ddtrace.profiling.collector import _memalloc

    _memalloc.start(64, 512, False)
    with pytest.raises(RuntimeError):
        _memalloc.start(64, 512, False)
    _memalloc.stop()


def test_is_started() -> None:
    from ddtrace.profiling.collector import _memalloc

    assert _memalloc.is_started() is False
    _memalloc.start(64, 512, False)
    try:
        assert _memalloc.is_started() is True
    finally:
        _memalloc.stop()
    assert _memalloc.is_started() is False


def test_start_wrong_arg() -> None:
    from ddtrace.profiling.collector import _memalloc

    with pytest.raises(TypeError, match="function takes exactly 3 arguments \\(1 given\\)"):
        _memalloc.start(2)  # type: ignore[call-arg]  # pyright: ignore[reportCallIssue]

    with pytest.raises(ValueError, match="the number of frames must be in range \\[1; 600\\]"):
        _memalloc.start(429496, 1, False)

    with pytest.raises(ValueError, match="the number of frames must be in range \\[1; 600\\]"):
        _memalloc.start(-1, 1, False)

    with pytest.raises(
        ValueError,
        match="the heap sample size must be in range \\[0; 4294967295\\]",
    ):
        _memalloc.start(64, -1, False)

    with pytest.raises(
        ValueError,
        match="the heap sample size must be in range \\[0; 4294967295\\]",
    ):
        _memalloc.start(64, 345678909876, False)


@pytest.mark.parametrize(
    "mem_domain_cycles",
    ((False, False), (True, True), (False, True, False, True, False)),
    ids=("obj-only", "obj-and-mem", "toggle-mem"),
)
def test_start_stop(mem_domain_cycles: tuple[bool, ...]) -> None:
    from ddtrace.profiling.collector import _memalloc

    for mem_domain_enabled in mem_domain_cycles:
        _memalloc.start(1, 1, mem_domain_enabled)
        _memalloc.stop()


@pytest.mark.subprocess(err=None, timeout=30)
def test_memalloc_survives_tracemalloc_reinstalling_stopped_hooks() -> None:
    import os
    import resource
    import tracemalloc

    from ddtrace.profiling.collector import _memalloc

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # no core dump if the child crashes
    _memalloc.start(32, 512, True)
    tracemalloc.start()
    _memalloc.stop()
    tracemalloc.stop()  # reinstalls the memalloc hooks it saved
    try:
        bytes(1000)
        bytearray(1000)  # MEM domain on 3.13 and 3.14
        [None] * 1000  # MEM domain on 3.12 and 3.15+
    except MemoryError:
        # If nothing can allocate, write a constant and fail without running more Python.
        os.write(1, b"allocating after tracemalloc.stop() raised MemoryError\n")
        os._exit(1)

    # Restarting must not save the reinstalled hooks as the allocator to forward to.
    _memalloc.start(32, 512, True)
    objects = [bytes(100) for _ in range(1000)]
    del objects
    _memalloc.stop()


@pytest.mark.skipif(not PY_312_OR_ABOVE, reason="the MEM domain hooks require Python 3.12+")
def test_obj_only_stop_keeps_third_party_mem_allocator() -> None:
    import tracemalloc

    from ddtrace.profiling.collector import _memalloc

    _memalloc.start(32, 512, True)
    _memalloc.stop()
    tracemalloc.start()
    try:
        # This cycle does not install the MEM hooks, so its stop() must not restore MEM over tracemalloc's hook.
        _memalloc.start(32, 512, False)
        _memalloc.stop()
        before = tracemalloc.get_traced_memory()[0]
        obj = _make_mem_domain_object(1 << 20)
        traced = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()
    del obj
    assert traced >= 1 << 20, f"tracemalloc traced only {traced} bytes for a 1 MiB MEM-domain allocation"


@pytest.mark.subprocess(err=None, timeout=30)
def test_stop_keeps_tracemalloc_tracing() -> None:
    import tracemalloc

    from ddtrace.profiling.collector import _memalloc

    _memalloc.start(32, 512, False)
    tracemalloc.start()
    _memalloc.stop()

    before = tracemalloc.get_traced_memory()[0]
    objects = [bytes(200) for _ in range(100_000)]
    traced = tracemalloc.get_traced_memory()[0] - before
    assert traced >= 200 * len(objects), f"tracemalloc traced {traced} bytes for {len(objects)} bytes(200) objects"


@pytest.mark.subprocess(err=None, timeout=30)
def test_start_uninstalls_hooks_when_building_result_fails() -> None:
    import ctypes

    from ddtrace.profiling.collector import _memalloc

    class PyMemAllocatorEx(ctypes.Structure):
        _fields_ = [(name, ctypes.c_void_p) for name in ("ctx", "malloc", "calloc", "realloc", "free")]

    def current_allocators() -> list[tuple[int, ...]]:
        allocators: list[tuple[int, ...]] = []
        for domain in (1, 2):  # PYMEM_DOMAIN_MEM, PYMEM_DOMAIN_OBJ
            allocator = PyMemAllocatorEx()
            ctypes.pythonapi.PyMem_GetAllocator(domain, ctypes.byref(allocator))
            allocators.append((allocator.ctx, allocator.malloc, allocator.calloc, allocator.realloc, allocator.free))
        return allocators

    before = current_allocators()
    _memalloc._test_fail_next_start_result()
    try:
        _memalloc.start(32, 512, True)
    except MemoryError:
        pass
    else:
        raise AssertionError("start() did not fail")
    assert current_allocators() == before
    assert not _memalloc.is_started()
    _memalloc.start(32, 512, True)
    _memalloc.stop()


# An OBJ-domain allocator wrapper that counts its mallocs, standing in for a third-party PEP 445 hook.
# PyMemAllocatorEx is declared here so it builds without the Python headers.
_PYMEM_WRAPPER_SOURCE = """
#include <stddef.h>
#include <stdlib.h>

typedef struct
{
    void* ctx;
    void* (*malloc)(void* ctx, size_t size);
    void* (*calloc)(void* ctx, size_t nelem, size_t elsize);
    void* (*realloc)(void* ctx, void* ptr, size_t new_size);
    void (*free)(void* ctx, void* ptr);
} allocator_t;

enum { PYMEM_DOMAIN_OBJ = 2 };
extern void PyMem_GetAllocator(int domain, allocator_t* allocator);
extern void PyMem_SetAllocator(int domain, allocator_t* allocator);

static allocator_t saved;
static allocator_t bypassed;
static long mallocs = 0;
/* Mallocs of at least 1 MiB, the size of memalloc's large probe. */
static long large_mallocs = 0;
/* Whether to fail 1- and 2-byte requests without forwarding them. */
static int reject_tiny = 0;

static int rejects(size_t size) { return reject_tiny && size >= 1 && size <= 2; }
static void count_malloc(size_t size)
{
    ++mallocs;
    large_mallocs += size >= 1 << 20;
}
static void* wrapper_malloc(void* ctx, size_t size)
{
    count_malloc(size);
    return rejects(size) ? NULL : saved.malloc(saved.ctx, size);
}
static void* wrapper_calloc(void* ctx, size_t nelem, size_t elsize)
{
    return rejects(nelem * elsize) ? NULL : saved.calloc(saved.ctx, nelem, elsize);
}
static void* wrapper_realloc(void* ctx, void* ptr, size_t size)
{
    return rejects(size) ? NULL : saved.realloc(saved.ctx, ptr, size);
}
static void wrapper_free(void* ctx, void* ptr) { saved.free(saved.ctx, ptr); }
static void bypassed_free(void* ctx, void* ptr) { bypassed.free(bypassed.ctx, ptr); }

void wrapper_start(int reject_tiny_requests)
{
    allocator_t hooks = { NULL, wrapper_malloc, wrapper_calloc, wrapper_realloc, wrapper_free };
    reject_tiny = reject_tiny_requests;
    PyMem_GetAllocator(PYMEM_DOMAIN_OBJ, &saved);
    PyMem_SetAllocator(PYMEM_DOMAIN_OBJ, &hooks);
}
void wrapper_stop(void) { PyMem_SetAllocator(PYMEM_DOMAIN_OBJ, &saved); }
/* Allocate through the allocator wrapper_start() saved, past the current one, and free through the current one,
 * calling its free directly unless forward_free is set. */
void wrapper_bypass_allocs(int forward_free)
{
    PyMem_GetAllocator(PYMEM_DOMAIN_OBJ, &bypassed);
    allocator_t hooks = {
        bypassed.ctx, wrapper_malloc, wrapper_calloc, wrapper_realloc, forward_free ? bypassed_free : bypassed.free
    };
    PyMem_SetAllocator(PYMEM_DOMAIN_OBJ, &hooks);
}
/* Like a pooling allocator: serve requests below 64 KiB from the allocator wrapper_start() saved, past the current
 * one, and forward larger ones to the current one.  Every block is reallocated and freed through the allocator that
 * allocated it. */
static int pools(size_t size) { return size < 64 * 1024; }
/* The live blocks forwarded to the current allocator.  They are at least 64 KiB each, so the table only fills up
 * with 4 GiB of them. */
static void* forwarded[1 << 16];
static size_t nforwarded = 0;
static void* forward(void* ptr)
{
    if (ptr) {
        if (nforwarded == sizeof(forwarded) / sizeof(*forwarded))
            abort();
        forwarded[nforwarded++] = ptr;
    }
    return ptr;
}
/* Return the index of ptr in forwarded, or nforwarded if the block was not forwarded. */
static size_t find_forwarded(void* ptr)
{
    size_t i = 0;
    while (i < nforwarded && forwarded[i] != ptr)
        ++i;
    return i;
}
static void* pooling_malloc(void* ctx, size_t size)
{
    count_malloc(size);
    return pools(size) ? saved.malloc(saved.ctx, size) : forward(bypassed.malloc(bypassed.ctx, size));
}
static void* pooling_calloc(void* ctx, size_t nelem, size_t elsize)
{
    return pools(nelem * elsize) ? saved.calloc(saved.ctx, nelem, elsize)
                                 : forward(bypassed.calloc(bypassed.ctx, nelem, elsize));
}
static void* pooling_realloc(void* ctx, void* ptr, size_t size)
{
    if (!ptr)
        return pools(size) ? saved.realloc(saved.ctx, ptr, size) : forward(bypassed.realloc(bypassed.ctx, ptr, size));
    size_t i = find_forwarded(ptr);
    if (i == nforwarded)
        return saved.realloc(saved.ctx, ptr, size);
    void* resized = bypassed.realloc(bypassed.ctx, ptr, size);
    if (resized)
        forwarded[i] = resized;
    return resized;
}
static void pooling_free(void* ctx, void* ptr)
{
    size_t i = find_forwarded(ptr);
    if (i == nforwarded) {
        saved.free(saved.ctx, ptr);
        return;
    }
    forwarded[i] = forwarded[--nforwarded];
    bypassed.free(bypassed.ctx, ptr);
}
void wrapper_pool_small_allocs(void)
{
    PyMem_GetAllocator(PYMEM_DOMAIN_OBJ, &bypassed);
    allocator_t hooks = { NULL, pooling_malloc, pooling_calloc, pooling_realloc, pooling_free };
    PyMem_SetAllocator(PYMEM_DOMAIN_OBJ, &hooks);
}
/* Replace only the malloc of the current allocator, forwarding to it, and keep its other functions and ctx. */
static void* replacing_malloc(void* ctx, size_t size)
{
    count_malloc(size);
    return bypassed.malloc(bypassed.ctx, size);
}
void wrapper_replace_malloc(void)
{
    PyMem_GetAllocator(PYMEM_DOMAIN_OBJ, &bypassed);
    allocator_t hooks = bypassed;
    hooks.malloc = replacing_malloc;
    PyMem_SetAllocator(PYMEM_DOMAIN_OBJ, &hooks);
}
/* Restore the allocator wrapper_replace_malloc() replaced the malloc of. */
void wrapper_restore_malloc(void) { PyMem_SetAllocator(PYMEM_DOMAIN_OBJ, &bypassed); }
long wrapper_mallocs(void) { return mallocs; }
long wrapper_large_mallocs(void) { return large_mallocs; }
"""


def _compile_pymem_wrapper(tmp_path: Path) -> str:
    if not shutil.which("gcc"):
        pytest.skip("gcc required to compile the allocator wrapper")
    source = tmp_path / "pymem_wrapper.c"
    source.write_text(_PYMEM_WRAPPER_SOURCE)
    wrapper = str(tmp_path / "pymem_wrapper.so")
    # The Python symbols resolve when the process loads the wrapper.
    linker_flags = ["-undefined", "dynamic_lookup"] if sys.platform == "darwin" else []
    subprocess.run(
        ["gcc", "-shared", "-fPIC", "-O1", *linker_flags, "-o", wrapper, str(source)], check=True, timeout=120
    )
    return wrapper


# Runs the start/stop steps given as arguments, then allocates and reports what saw the allocations.
_ALLOCATOR_CHAIN_SCENARIO = """
import ctypes
import os
import resource
import sys
import tracemalloc

from ddtrace.internal.datadog.profiling import ddup
from ddtrace.profiling.collector import _memalloc

resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # no core dump if the child crashes
ddup.config(service="test", output_filename=os.environ["PPROF_PREFIX"])
ddup.start()
wrapper = ctypes.PyDLL(os.environ["PYMEM_WRAPPER"]) if "PYMEM_WRAPPER" in os.environ else None
if wrapper:
    wrapper.wrapper_mallocs.restype = ctypes.c_long
steps = {
    "memalloc.start": lambda: _memalloc.start(32, 1024, True),
    "memalloc.stop": _memalloc.stop,
    "tracemalloc.start": tracemalloc.start,
    "tracemalloc.stop": tracemalloc.stop,
    "wrapper.start": lambda: wrapper.wrapper_start(0),
    "wrapper.start-rejecting-tiny": lambda: wrapper.wrapper_start(1),
    "wrapper.stop": lambda: wrapper.wrapper_stop(),
    "wrapper.bypass-allocs": lambda: wrapper.wrapper_bypass_allocs(0),
    "wrapper.bypass-allocs-forwarding-free": lambda: wrapper.wrapper_bypass_allocs(1),
    "wrapper.pool-small-allocs": lambda: wrapper.wrapper_pool_small_allocs(),
    "wrapper.replace-malloc": lambda: wrapper.wrapper_replace_malloc(),
    "wrapper.restore-malloc": lambda: wrapper.wrapper_restore_malloc(),
    "pymem.setup-debug-hooks": ctypes.pythonapi.PyMem_SetupDebugHooks,
}
for step in sys.argv[1:]:
    steps[step]()


def allocate_after_scenario():
    # bytearray and list item arrays also exercise the MEM domain on 3.12+.  The large bytes object is an OBJ-domain
    # allocation that pooling allocators forward.
    return [(bytes(200), bytearray(100), [None] * 10) for _ in range(10_000)], bytes(1 << 20)


wrapper_mallocs = wrapper.wrapper_mallocs() if wrapper else 0
traced = tracemalloc.get_traced_memory()[0]
objects = allocate_after_scenario()
traced = tracemalloc.get_traced_memory()[0] - traced
wrapper_mallocs = (wrapper.wrapper_mallocs() if wrapper else 0) - wrapper_mallocs
if not _memalloc.is_started():
    _memalloc.start(32, 1024, True)  # a new heap tracker, which must not have seen the objects
_memalloc.heap()
ddup.upload()
print(traced, wrapper_mallocs)
"""


@pytest.mark.parametrize(
    "steps,tracemalloc_traces,memalloc_samples,wrapper_wraps",
    (
        pytest.param("tracemalloc.start memalloc.start", True, True, False, id="tracemalloc-first"),
        pytest.param("memalloc.start tracemalloc.start", True, True, False, id="memalloc-first"),
        pytest.param(
            "memalloc.start tracemalloc.start tracemalloc.stop", False, True, False, id="tracemalloc-stopped-on-top"
        ),
        pytest.param("memalloc.start tracemalloc.start memalloc.stop", True, False, False, id="memalloc-stopped-under"),
        pytest.param(
            "memalloc.start tracemalloc.start memalloc.stop memalloc.start",
            True,
            True,
            False,
            id="memalloc-restarted-under",
        ),
        pytest.param(
            "memalloc.start tracemalloc.start memalloc.stop tracemalloc.stop memalloc.start",
            False,
            True,
            False,
            id="tracemalloc-stopped-while-memalloc-stopped",
        ),
        pytest.param(
            "memalloc.start tracemalloc.start memalloc.stop tracemalloc.stop tracemalloc.start memalloc.start",
            True,
            True,
            False,
            id="tracemalloc-restarted-while-memalloc-stopped",
        ),
        # tracemalloc.stop() restores the allocator from before tracemalloc.start(), which drops the memalloc
        # hooks installed on top of tracemalloc's until memalloc restarts.
        pytest.param(
            "tracemalloc.start memalloc.start tracemalloc.stop", False, False, False, id="tracemalloc-stopped-under"
        ),
        pytest.param(
            "tracemalloc.start memalloc.start tracemalloc.stop memalloc.stop memalloc.start",
            False,
            True,
            False,
            id="memalloc-restarted-after-tracemalloc-stopped-under",
        ),
        pytest.param(
            "memalloc.start wrapper.start tracemalloc.start memalloc.stop memalloc.start",
            True,
            True,
            True,
            id="memalloc-restarted-under-two-wrappers",
        ),
        # The restart must not find the memalloc hooks unreachable because the probe allocations fail or skip them.
        pytest.param(
            "memalloc.start wrapper.start-rejecting-tiny memalloc.stop memalloc.start",
            False,
            True,
            True,
            id="memalloc-restarted-under-wrapper-rejecting-probe",
        ),
        # Only the MEM-domain allocations reach memalloc past a wrapper bypassing its OBJ-domain hooks.
        pytest.param(
            "wrapper.start memalloc.start wrapper.bypass-allocs memalloc.stop memalloc.start",
            False,
            PY_312_OR_ABOVE,
            True,
            id="memalloc-restarted-under-allocs-bypassing-it",
        ),
        pytest.param(
            "wrapper.start memalloc.start wrapper.bypass-allocs-forwarding-free memalloc.stop memalloc.start",
            False,
            PY_312_OR_ABOVE,
            True,
            id="memalloc-restarted-under-allocs-bypassing-it-forwarding-free",
        ),
        # The restart must not find the memalloc hooks unreachable because the small probe allocations skip them.
        pytest.param(
            "wrapper.start memalloc.start wrapper.pool-small-allocs memalloc.stop memalloc.start",
            False,
            True,
            True,
            id="memalloc-restarted-under-wrapper-pooling-small-allocs",
        ),
        # tracemalloc saves the wrapper replacing the malloc of the memalloc hooks, then restores it after the
        # wrapper's out-of-order stop let memalloc's stop() uninstall the hooks.  The restart must not save it.
        pytest.param(
            "memalloc.start wrapper.replace-malloc tracemalloc.start wrapper.restore-malloc memalloc.stop "
            "tracemalloc.stop memalloc.start",
            False,
            True,
            True,
            id="memalloc-restarted-over-partially-replaced-hooks-restored-after-stop",
        ),
        # PyMem_SetupDebugHooks() wraps the current allocator unless the debug hooks of PYTHONMALLOC=debug are on top.
        pytest.param(
            "memalloc.start memalloc.stop pymem.setup-debug-hooks",
            False,
            False,
            False,
            id="debug-hooks-set-up-after-memalloc-stopped",
        ),
    ),
)
def test_allocator_chain_start_stop_orderings(
    steps: str,
    tracemalloc_traces: bool,
    memalloc_samples: bool,
    wrapper_wraps: bool,
    tmp_path: Path,
    python_process: PythonProcess,
) -> None:
    env = {**os.environ, "PPROF_PREFIX": str(tmp_path / "profile")}
    if "wrapper." in steps:
        env["PYMEM_WRAPPER"] = _compile_pymem_wrapper(tmp_path)
    if "pymem.setup-debug-hooks" in steps:
        env["PYTHONMALLOC"] = "debug"

    result = python_process(_ALLOCATOR_CHAIN_SCENARIO, args=tuple(steps.split()), env=env, timeout=60)

    assert result.returncode == 0, f"the process exited with {result.returncode}: {result.stderr[-2000:]!r}"
    traced, wrapper_mallocs = map(int, result.stdout.split())
    assert (traced >= 200 * 10_000) == tracemalloc_traces, f"tracemalloc traced {traced} bytes"
    assert (wrapper_mallocs >= 10_000) == wrapper_wraps, f"the wrapper saw {wrapper_mallocs} mallocs"
    profile = pprof_utils.parse_newest_profile(f"{env['PPROF_PREFIX']}.{result.pid}", assert_samples=False)
    heap_samples = pprof_utils.get_samples_with_value_type(profile, "heap-space")
    sampled = len(pprof_utils.get_samples_with_function(profile, heap_samples, "allocate_after_scenario"))
    assert (sampled > 0) == memalloc_samples, f"memalloc sampled {sampled} live allocations"


# Runs the steps given as arguments, then reports whether the wrapper saw a malloc of at least 1 MiB during the last
# one, a memalloc.start, after the collector's log messages.
_HOOKS_STATUS_SCENARIO = """
import ctypes
import logging
import os
import resource
import sys

from ddtrace.profiling.collector import memalloc

resource.setrlimit(resource.RLIMIT_CORE, (0, 0))  # no core dump if the child crashes
memalloc.LOG.addHandler(logging.StreamHandler(sys.stdout))
memalloc.LOG.setLevel(logging.DEBUG)
wrapper = ctypes.PyDLL(os.environ["PYMEM_WRAPPER"])
wrapper.wrapper_large_mallocs.restype = ctypes.c_long
collector = memalloc.MemoryCollector(heap_sample_size=1024)
steps = {
    "memalloc.start": collector.start,
    "memalloc.stop": collector.stop,
    "wrapper.start": lambda: wrapper.wrapper_start(0),
    "wrapper.start-rejecting-tiny": lambda: wrapper.wrapper_start(1),
    "wrapper.pool-small-allocs": lambda: wrapper.wrapper_pool_small_allocs(),
    "wrapper.replace-malloc": lambda: wrapper.wrapper_replace_malloc(),
}
for step in sys.argv[1:-1]:
    steps[step]()
large_mallocs = wrapper.wrapper_large_mallocs()
steps[sys.argv[-1]]()
print(wrapper.wrapper_large_mallocs() > large_mallocs)
objects = [object() for _ in range(10_000)]
collector.stop()
"""


@pytest.mark.parametrize(
    "steps,message,large_probe_ran",
    (
        # The small probe allocations reach the hooks, so the restart skips the large one.
        pytest.param("memalloc.start wrapper.start memalloc.stop memalloc.start", None, False, id="reached"),
        pytest.param(
            "wrapper.start memalloc.start wrapper.pool-small-allocs memalloc.stop memalloc.start",
            None,
            True,
            id="reached-by-large-probe",
        ),
        pytest.param(
            "memalloc.start wrapper.replace-malloc memalloc.stop memalloc.start",
            "[profiling] memalloc hooks for the OBJ allocator domain were partially replaced by another allocator; "
            "the memory profile may be incomplete",
            False,
            id="partially-replaced",
        ),
        pytest.param(
            "memalloc.start wrapper.start-rejecting-tiny memalloc.stop memalloc.start",
            "[profiling] memalloc could not check whether its hooks for the OBJ allocator domain are still installed; "
            "they were not reinstalled and the memory profile may be incomplete",
            False,
            id="unverified",
        ),
    ),
)
def test_memory_collector_start_checks_installed_hooks(
    steps: str, message: Optional[str], large_probe_ran: bool, tmp_path: Path, python_process: PythonProcess
) -> None:
    env = {**os.environ, "PYMEM_WRAPPER": _compile_pymem_wrapper(tmp_path)}
    result = python_process(_HOOKS_STATUS_SCENARIO, args=tuple(steps.split()), env=env, timeout=60, text=True)

    assert result.returncode == 0, f"the process exited with {result.returncode}: {result.stderr[-2000:]!r}"
    assert result.stdout.splitlines() == [*([message] if message else []), str(large_probe_ran)]


def test_heap_stress() -> None:
    from ddtrace.profiling.collector import _memalloc

    # This should run for a few seconds, and is enough to spot potential segfaults.
    _memalloc.start(64, 1024, False)
    try:
        x: list[object] = []

        for _ in range(20):
            for _ in range(1000):
                x.append(object())
            _memalloc.heap()
            del x[:100]
    finally:
        _memalloc.stop()


@pytest.mark.parametrize("heap_sample_size", (0, 512 * 1024, 1024 * 1024, 2048 * 1024, 4096 * 1024))
def test_memalloc_speed(benchmark: Any, heap_sample_size: int) -> None:
    if heap_sample_size:
        with memalloc.MemoryCollector(heap_sample_size=heap_sample_size):
            benchmark(_allocate_1k)
    else:
        benchmark(_allocate_1k)


@pytest.mark.parametrize(
    "enabled,predicates",
    (
        (
            True,
            (
                lambda v: v >= 512 * 1024,
                lambda v: v > 1,
                lambda v: v > 512,
                lambda v: v == 512 * 1024 * 1024,
            ),
        ),
        (
            False,
            (
                lambda v: v == 0,
                lambda v: v == 0,
                lambda v: v == 0,
                lambda v: v == 0,
            ),
        ),
    ),
)
def test_memalloc_sample_size(
    enabled: bool, predicates: list[Callable[[int], bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DD_PROFILING_HEAP_ENABLED", str(enabled).lower())
    config = ProfilingConfig()

    assert config.heap.enabled is enabled

    for predicate, default in zip(predicates, (1024 * 1024, 1, 512, 512 * 1024 * 1024)):
        assert predicate(_derive_default_heap_sample_size(config.heap, default))


def test_heap_sample_size_zero_samples_nothing(tmp_path: Path) -> None:
    output_filename = _setup_profiling_prelude(tmp_path, "test_heap_sample_size_zero_samples_nothing")
    # The ddup profile is process-wide, so flush samples that earlier tests exported without uploading.
    ddup.upload()

    with memalloc.MemoryCollector(heap_sample_size=0) as mc:
        live_objects = [_allocate_1k() for _ in range(10)]  # noqa: F841
        mc.snapshot()
    ddup.upload()

    profile = pprof_utils.parse_newest_profile(output_filename, assert_samples=False)
    alloc_samples_idx = pprof_utils.get_sample_type_index(profile, "alloc-samples")
    assert sum(sample.value[alloc_samples_idx] for sample in profile.sample) == 0


def test_heap_sample_size_max_draws_full_range_targets() -> None:
    """With heap_sample_size=UINT32_MAX, sampling targets have that mean and are not truncated to 32 bits."""
    from ddtrace.profiling.collector import _memalloc

    heap_sample_size = 2**32 - 1
    with memalloc.MemoryCollector(heap_sample_size=heap_sample_size):
        # Fixed seeds make the draws deterministic. About 37% of geometric gaps exceed their mean.
        targets = [_memalloc._test_heap_next_sample_size(seed) for seed in range(1000)]

    assert min(targets) >= 1
    assert max(targets) > heap_sample_size
    assert 0.5 * heap_sample_size <= sum(targets) / len(targets) <= 1.5 * heap_sample_size


@pytest.mark.parametrize("size", [100, 2839, 4500])
def test_heap_live_count_is_unbiased(size: int) -> None:
    """Summed heap-live-samples of sampled allocations estimate their count divided by the sampling probability."""
    from ddtrace.profiling.collector import _memalloc

    heap_sample_size = 4096
    draws = 1_000_000
    with memalloc.MemoryCollector(heap_sample_size=heap_sample_size):
        # A fixed seed makes the draws deterministic.
        total = _memalloc._test_heap_live_count_sum(size, 0, draws)

    expected = draws / (1.0 - (1.0 - 1.0 / heap_sample_size) ** size)
    # Rounding has a standard deviation of at most 0.5 * sqrt(draws), under 0.04% of expected. Truncating
    # the weights would undercount by about 1% for size 100, 33% for 4500 and 50% for 2839.
    assert abs(total - expected) <= 0.002 * expected, f"Expected about {expected:.0f}, got {total}"


def test_no_duplicate_dropped_frames_indicator(tmp_path: Path) -> None:
    """Regression test for duplicate dropped frames indicator bug.

    This test verifies that when export_sample() is called multiple times on the same
    sample with dropped frames, the "<N frame(s) omitted>" indicator frame is only
    added once, not multiple times.

    The bug occurred when:
    1. A sample had dropped frames (deep stack > max_nframes)
    2. export_sample() was called, adding the indicator frame
    3. export_sample() was called again before clear()
    4. Another indicator frame was incorrectly added

    This test creates allocations from a very deep stack to trigger frame dropping,
    calls snapshot twice in a row, and checks that no sample has duplicate
    "<N frame(s) omitted>" frames.
    """
    from ddtrace.internal.settings.profiling import config

    output_filename = _setup_profiling_prelude(tmp_path, "test_no_duplicate_dropped_frames_indicator")

    # Stack depth that should exceed max_nframes to trigger frame dropping
    DEEP_STACK_DEPTH = 100

    # Verify that max_nframes is less than our deep stack depth
    # config.max_frames corresponds to DD_PROFILING_MAX_FRAMES (default 64)
    assert config.max_frames < DEEP_STACK_DEPTH, (
        f"Test requires DD_PROFILING_MAX_FRAMES ({config.max_frames}) < {DEEP_STACK_DEPTH} to trigger frame dropping"
    )

    # Create a very deep call stack to trigger frame dropping
    def make_deep_stack(depth: int) -> list[object]:
        """Recursively creates a call stack of given depth."""
        if depth == 0:
            # Allocate at the leaf to create a sample
            return [object() for _ in range(100)]
        return make_deep_stack(depth - 1)

    mc = memalloc.MemoryCollector(heap_sample_size=64)

    # Keep allocated objects alive throughout both snapshots
    junk = []

    with mc:
        # Create allocations from a deep stack to trigger frame dropping
        for _ in range(10):
            junk.append(make_deep_stack(DEEP_STACK_DEPTH))

        # Call snapshot twice in a row to potentially export the same sample multiple times
        # The objects in junk remain alive, so the samples persist across both exports
        mc.snapshot_and_parse_pprof(output_filename, assert_samples=False)
        profile = mc.snapshot_and_parse_pprof(output_filename)

    # Check each sample for duplicate dropped frames indicators
    for sample_idx, sample in enumerate(profile.sample):
        omitted_frame_count = 0
        omitted_frame_locations = []

        for location_id in sample.location_id:
            location = pprof_utils.get_location_with_id(profile, location_id)
            if location.line:
                function = pprof_utils.get_function_with_id(profile, location.line[0].function_id)
                function_name = profile.string_table[function.name]

                # Check if this is a dropped frames indicator
                # The format is: "<N frame(s) omitted>" or "<N frames omitted>"
                if "omitted>" in function_name and function_name.startswith("<"):
                    omitted_frame_count += 1
                    omitted_frame_locations.append(function_name)

        # Assert that we don't have duplicate dropped frames indicators
        assert omitted_frame_count <= 1, (
            f"Sample {sample_idx} has {omitted_frame_count} dropped frames indicators "
            f"(expected at most 1). Found: {omitted_frame_locations}"
        )


def test_max_nframe_above_backend_limit_keeps_locations_within_limit(tmp_path: Path) -> None:
    output_filename = _setup_profiling_prelude(
        tmp_path, "test_max_nframe_above_backend_limit_keeps_locations_within_limit"
    )

    def make_deep_stack(depth: int) -> list[object]:
        if depth == 0:
            return [object() for _ in range(100)]
        return make_deep_stack(depth - 1)

    # The backend accepts at most 600 locations per sample. 600 is also the largest
    # max_nframe _memalloc.start accepts, which leaves no room for the omitted-frames location.
    backend_max_locations = 600
    mc = memalloc.MemoryCollector(max_nframe=backend_max_locations, heap_sample_size=64)

    junk = []
    with mc:
        for _ in range(10):
            junk.append(make_deep_stack(backend_max_locations + 100))
        profile = mc.snapshot_and_parse_pprof(output_filename)

    assert max(len(sample.location_id) for sample in profile.sample) == backend_max_locations


def _allocate_at_depth(depth: int, held: list[bytearray]) -> int:
    """Recurse `depth` times, allocate, and return how many Python frames were on the stack at the leaf."""
    if depth > 0:
        return _allocate_at_depth(depth - 1, held)
    for _ in range(200):
        held.append(bytearray(512))
    frame_count: int = 0
    frame: Optional[FrameType] = sys._getframe()
    while frame is not None:
        frame_count += 1
        frame = frame.f_back
    return frame_count


def test_memory_collector_reports_true_omitted_frame_count(tmp_path: Path) -> None:
    """Truncated memory samples report how many frames were cut, not just "1 frame omitted"."""
    output_filename: str = _setup_profiling_prelude(tmp_path, "test_memory_collector_reports_true_omitted_frame_count")
    max_frames: int = 64
    depth: int = 100

    held: list[bytearray] = []
    with memalloc.MemoryCollector(max_nframe=max_frames, heap_sample_size=64) as mc:
        stack_depth: int = _allocate_at_depth(depth, held)
        profile: "pprof_pb2.Profile" = mc.snapshot_and_parse_pprof(output_filename)
    expected_omitted: int = stack_depth - max_frames
    assert expected_omitted > depth - max_frames

    bytearray_line: int = _allocate_at_depth.__code__.co_firstlineno + 5
    omitted_counts: set[int] = set()
    for sample in profile.sample:
        leaf_line: int = pprof_utils.get_location_with_id(profile, sample.location_id[0]).line[0].line
        names: list[str] = [
            profile.string_table[
                pprof_utils.get_function_with_id(
                    profile, pprof_utils.get_location_with_id(profile, location_id).line[0].function_id
                ).name
            ]
            for location_id in sample.location_id
        ]
        # Only the bytearray allocation at the bottom of the recursion has the measured depth. Python
        # 3.9/3.10 also allocate frame objects while recursing (shallower stacks), and a GC finalizer
        # can run on top of the leaf (one frame deeper).
        if names[0] != "_allocate_at_depth" or leaf_line != bytearray_line:
            continue
        match: Optional[re.Match[str]] = re.fullmatch(r"<(\d+) frames? omitted>", names[-1])
        assert match is not None, f"Expected an omitted-frames marker at the root of {names}"
        omitted_counts.add(int(match.group(1)))

    assert omitted_counts == {expected_omitted}

    # pytest's own frames sit above the recursion, so pick the bucket from the measured depth
    bucket_edges: tuple[int, ...] = (64, 128, 256, 599)
    expected_bucket: int = next((i for i, edge in enumerate(bucket_edges) if stack_depth <= edge), len(bucket_edges))
    bucket_name: str = (
        f"le_{bucket_edges[expected_bucket]}" if expected_bucket < len(bucket_edges) else f"gt_{bucket_edges[-1]}"
    )

    metadata_files: list[str] = pprof_utils.get_internal_metadata_files(output_filename)
    with open(metadata_files[-1]) as fp:
        metadata: dict[str, Any] = json.load(fp)
    for collector in ("alloc", "heap"):
        stats: dict[str, Any] = metadata["frame_truncation"][collector]
        assert stats["max_frames"] == max_frames
        assert stats["samples_truncated"] > 0
        assert stats["max_depth"] >= stack_depth
        assert stats["depth_buckets"][bucket_name] > 0
    assert metadata["memalloc_walk_ns"] > 0

    del held


def test_memory_collector_stack_order(tmp_path: Path) -> None:
    """Test that stack frames are reported in leaf-to-root order (innermost to outermost).

    This test verifies the fix for upside-down flamegraphs by ensuring that when we have
    a call chain like outer() -> middle() -> inner() -> allocation, the frames are
    reported in the order: inner, middle, outer (leaf-to-root).
    """
    output_filename = _setup_profiling_prelude(tmp_path, "test_memory_collector_stack_order")

    # Define nested functions to create a known call stack
    def outer_frame() -> Union[tuple[None, ...], bytearray]:
        return middle_frame()

    def middle_frame() -> Union[tuple[None, ...], bytearray]:
        return inner_frame()

    def inner_frame() -> Union[tuple[None, ...], bytearray]:
        # This is the leaf frame where the actual allocation happens
        return _create_allocation(256)

    mc = memalloc.MemoryCollector(heap_sample_size=64)

    with mc:
        # Create allocations with our known call stack
        data = []
        for _ in range(20):
            data.append(outer_frame())

        profile = mc.snapshot_and_parse_pprof(output_filename)

    # Get samples with alloc-space > 0
    alloc_space_idx = pprof_utils.get_sample_type_index(profile, "alloc-space")
    samples = [s for s in profile.sample if s.value[alloc_space_idx] > 0]

    assert len(samples) > 0, "Should have captured allocation samples"

    # Helper to create StackLocation with just function name
    def loc(f_name: str) -> pprof_utils.StackLocation:
        return pprof_utils.StackLocation(function_name=f_name, filename="", line_no=-1)

    # Verify we have a sample with the expected stack order: inner, middle, outer (leaf-to-root)
    pprof_utils.assert_profile_has_sample(
        profile,
        samples,
        expected_sample=pprof_utils.StackEvent(
            # Memory profiler uses Python C APIs to get thread id and there's
            # no Python C API to get thread name. We can consider using Echion's
            # ThreadInfoMap to get thread_name. DataDog::Sample::push_threadinfo()
            # uses thread_id as a fallback for thread_name.
            thread_name=str(threading.main_thread().ident),
            thread_id=threading.main_thread().ident,
            locations=[
                loc("inner_frame"),
                loc("middle_frame"),
                loc("outer_frame"),
            ],
        ),
        print_samples_on_failure=True,
    )


@pytest.mark.subprocess()
def test_memalloc_allocator_hook_does_not_release_gil() -> None:
    """Regression test for IR-49169: memory profiler crash from GIL release during allocator hook.

    The allocator hook calls PyObject_CallObject(threading.current_thread()) which
    re-enters the eval loop. _Py_HandlePending can then release the GIL (when other
    threads are waiting) or trigger GC, corrupting partially-constructed objects.
    If the bug is present, this test segfaults.
    """
    import threading
    import time

    from ddtrace.profiling.collector import _memalloc

    # sample_size=1: sample nearly every allocation so the hook fires
    # during dictresize's internal malloc while the dict is inconsistent.
    _memalloc.start(64, 1, False)

    stop = threading.Event()
    shared: dict[str, object] = {}

    def mutate(tid: int) -> None:
        i = 0
        while not stop.is_set():
            for j in range(100):
                shared[f"{tid}_{i}_{j}"] = [0] * 10
            i += 1
            if i % 5 == 0:
                shared.clear()

    def read() -> None:
        while not stop.is_set():
            try:
                list(shared.items())
            except RuntimeError:
                pass

    threads = []
    for i in range(4):
        threads.append(threading.Thread(target=mutate, args=(i,)))
    for _ in range(4):
        threads.append(threading.Thread(target=read))
    for t in threads:
        t.start()

    time.sleep(5)
    stop.set()

    for t in threads:
        t.join(timeout=10)

    _memalloc.stop()


# ---------------------------------------------------------------------------
# PYMEM_DOMAIN_MEM tests
# ---------------------------------------------------------------------------

# Computed at import, so _make_mem_domain_object leaves no live allocations (such as
# struct's format cache) under its frame once its result is freed.
_PTR_SIZE: int = struct.calcsize("P")


def _make_mem_domain_object(size_bytes: int) -> object:
    """Return an object whose primary allocation goes through PYMEM_DOMAIN_MEM.

    On Python 3.13 and 3.14, bytearray stores its buffer with PyMem_Malloc
    (PYMEM_DOMAIN_MEM). Python 3.15 stores that buffer in a bytes object
    (PYMEM_DOMAIN_OBJ; CPython gh-139871), so bytearray is no longer a
    MEM-domain vehicle. On 3.12 and 3.15+, PyList_New calls PyMem_Calloc
    (PYMEM_DOMAIN_MEM) for the ob_item pointer array, so [None] * N produces a
    dominant MEM allocation of N * sizeof(void*) bytes (the list header itself
    goes through PYMEM_DOMAIN_OBJ).
    """
    if PY_313_OR_ABOVE and not PY_315_OR_ABOVE:
        return bytearray(size_bytes)
    # PyList_New calls PyMem_Calloc (PYMEM_DOMAIN_MEM) for the ob_item pointer
    # array; N pointers × sizeof(void*) bytes → size_bytes total.  Using
    # _PTR_SIZE so this stays correct on 32-bit builds where pointers
    # are 4 bytes.  The list header (PyListObject) goes through PYMEM_DOMAIN_OBJ
    # and is negligible in size.
    n_ptrs: int = size_bytes // _PTR_SIZE
    return [None] * n_ptrs


def _count_heap_samples_with_function(
    profile: pprof_pb2.Profile, samples: Sequence[pprof_pb2.Sample], function_name: str
) -> int:
    """Count heap-space samples whose stacktrace contains the given function name.

    Used by MEM-domain tests to avoid false positives from unrelated heap-space
    samples produced by ddup upload / pprof serialization paths.
    """
    return sum(1 for sample in samples if has_function_in_profile_sample(profile, sample, function_name))


@pytest.mark.skipif(not PY_312_OR_ABOVE, reason="MEM-domain hooks are only installed on Python 3.12+")
def test_mem_domain_allocations_appear_in_heap_samples(tmp_path: Path) -> None:
    """A large PYMEM_DOMAIN_MEM allocation must produce heap-space samples."""
    output_filename: str = _setup_profiling_prelude(tmp_path, "test_mem_domain_heap_samples")

    # 512 KB sampling interval; 16 MB allocation → expected ~32 samples.
    mc: memalloc.MemoryCollector = memalloc.MemoryCollector(heap_sample_size=512 * 1024, mem_domain_enabled=True)
    obj: object
    with mc:
        obj = _make_mem_domain_object(16 * 1024 * 1024)
        mc.snapshot()

    ddup.upload()

    profile = pprof_utils.parse_newest_profile(output_filename)
    samples = pprof_utils.get_samples_with_value_type(profile, "heap-space")
    assert len(samples) > 0, (
        f"Expected heap-space samples from a 16 MB PYMEM_DOMAIN_MEM allocation on Python {sys.version_info[:2]}"
    )

    del obj


@pytest.mark.skipif(
    not (PY_313_OR_ABOVE and not PY_315_OR_ABOVE),
    reason="bytearray uses PYMEM_DOMAIN_MEM only on Python 3.13 and 3.14",
)
def test_bytearray_tracked_on_py313(tmp_path: Path) -> None:
    """bytearray allocates its internal buffer via PYMEM_DOMAIN_MEM on Python 3.13 and 3.14.

    Before adding MEM domain hooks it was invisible to the profiler (existing
    tests work around this by using ``(None,) * N`` instead).  This test
    confirms it is now captured. Python 3.15 stores that buffer in a bytes
    object (PYMEM_DOMAIN_OBJ), so a passing heap sample there does not validate
    MEM-domain tracking.
    """
    output_filename: str = _setup_profiling_prelude(tmp_path, "test_bytearray_tracked_py313")

    mc: memalloc.MemoryCollector = memalloc.MemoryCollector(heap_sample_size=512 * 1024, mem_domain_enabled=True)
    ba: bytearray
    with mc:
        ba = bytearray(8 * 1024 * 1024)  # 8 MB via PyMem_Malloc (MEM domain, 3.13–3.14)
        mc.snapshot()

    ddup.upload()

    profile = pprof_utils.parse_newest_profile(output_filename)
    samples = pprof_utils.get_samples_with_value_type(profile, "heap-space")
    assert len(samples) > 0, (
        "bytearray(8 MB) should produce heap-space samples on Python 3.13 and 3.14 now that PYMEM_DOMAIN_MEM is hooked"
    )

    del ba


@pytest.mark.skipif(not PY_312_OR_ABOVE, reason="MEM-domain hooks are only installed on Python 3.12+")
def test_mem_domain_free_untracks(tmp_path: Path) -> None:
    """MEM free hook must untrack the allocation so heap-space drops after del.

    Filters samples to only those whose stacktrace includes
    ``_make_mem_domain_object`` so unrelated heap-space samples (e.g. from ddup
    upload or pprof serialization paths) cannot influence the result.
    """
    output_filename: str = _setup_profiling_prelude(tmp_path, "test_mem_domain_free_untracks")
    mc: memalloc.MemoryCollector = memalloc.MemoryCollector(heap_sample_size=512 * 1024, mem_domain_enabled=True)

    samples_after_alloc: int
    samples_after_free: int

    with mc:
        obj: object = _make_mem_domain_object(16 * 1024 * 1024)
        mc.snapshot()
        ddup.upload()
        profile = pprof_utils.parse_newest_profile(output_filename)
        heap_samples = pprof_utils.get_samples_with_value_type(profile, "heap-space")
        samples_after_alloc = _count_heap_samples_with_function(profile, heap_samples, "_make_mem_domain_object")

        del obj
        mc.snapshot()
        ddup.upload()
        # With the object freed, this profile is empty unless an unrelated allocation
        # happened to be sampled since the last upload.
        profile = pprof_utils.parse_newest_profile(output_filename, assert_samples=False)
        heap_samples = pprof_utils.get_samples_with_value_type(profile, "heap-space")
        samples_after_free = _count_heap_samples_with_function(profile, heap_samples, "_make_mem_domain_object")

    assert samples_after_alloc > 0, "Expected heap-space samples attributed to _make_mem_domain_object after alloc"
    assert samples_after_free == 0, (
        f"Expected no _make_mem_domain_object heap-space samples after del "
        f"(alloc={samples_after_alloc}, free={samples_after_free})"
    )


@pytest.mark.skipif(not PY_312_OR_ABOVE, reason="MEM-domain hooks are only installed on Python 3.12+")
def test_mem_domain_realloc_retracks(tmp_path: Path) -> None:
    """Growing a list (reallocs ob_item via PyMem_Realloc) must not corrupt the heap tracker."""
    output_filename: str = _setup_profiling_prelude(tmp_path, "test_mem_domain_realloc")
    # heap_sample_size=1 samples every allocation, so the result does not depend on the sampling draws.
    mc: memalloc.MemoryCollector = memalloc.MemoryCollector(heap_sample_size=1, mem_domain_enabled=True)
    lst: list[None]
    with mc:
        lst = []
        # repeated appends trigger ob_item reallocs; repeat() yields no new objects to sample
        for _ in itertools.repeat(None, 200_000):
            lst.append(None)
        mc.snapshot()
    ddup.upload()
    profile = pprof_utils.parse_newest_profile(output_filename)
    samples = pprof_utils.get_samples_with_value_type(profile, "heap-space")
    heap_space_idx = pprof_utils.get_sample_type_index(profile, "heap-space")
    domains = pprof_utils.get_label_str_values(profile, samples, ALLOCATOR_DOMAIN_KEY)
    live_mem_bytes = sum(
        sample.value[heap_space_idx] for sample, domain in zip(samples, domains) if domain == ALLOCATOR_DOMAIN_MEM
    )
    # The final ob_item buffer holds 200,000 pointers and is tracked only if the realloc hook re-tracks it.
    assert live_mem_bytes >= 200_000 * 8, (
        f"Expected the final list buffer in the live MEM heap, got {live_mem_bytes} bytes"
    )
    del lst


@pytest.mark.skipif(not PY_312_OR_ABOVE, reason="MEM-domain hooks are only installed on Python 3.12+")
def test_obj_and_mem_domain_coexist(tmp_path: Path) -> None:
    """OBJ and MEM allocations in the same session must not corrupt heap tracker state."""
    output_filename: str = _setup_profiling_prelude(tmp_path, "test_obj_mem_coexist")
    # heap_sample_size=1 samples every allocation, so the result does not depend on the sampling draws.
    mc: memalloc.MemoryCollector = memalloc.MemoryCollector(heap_sample_size=1, mem_domain_enabled=True)
    d: dict[int, int]
    lst: list[None]
    with mc:
        d = {i: i for i in range(5_000)}  # OBJ domain
        lst = [None] * 200_000  # MEM domain (ob_item)
        mc.snapshot()
    ddup.upload()
    profile = pprof_utils.parse_newest_profile(output_filename)
    samples = pprof_utils.get_samples_with_value_type(profile, "heap-space")
    assert len(samples) > 0, "OBJ + MEM coexistence test: expected heap-space samples"
    del d, lst


# Subprocess: timeline_enabled is global state that cannot be reset, so this must
# run in its own process to avoid poisoning other tests.
@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_HEAP_SAMPLE_SIZE="256",
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_heap_birth_timestamp",
    )
)
def test_heap_samples_have_birth_timestamp() -> None:
    """Every heap live sample must carry a per-sample birth timestamp (end_timestamp_ns label)."""
    import os

    from ddtrace.profiling.profiler import Profiler
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.test_memalloc import _allocate_1k

    pprof_prefix = os.environ["DD_PROFILING_OUTPUT_PPROF"]
    output_filename = pprof_prefix + "." + str(os.getpid())

    p = Profiler()
    p.start()
    live_objects = _allocate_1k()
    p.stop()

    profile = pprof_utils.parse_newest_profile(output_filename)
    heap_samples = pprof_utils.get_samples_with_value_type(profile, "heap-space")
    assert len(heap_samples) > 0, "Expected heap-space samples in profile"

    for sample in heap_samples:
        ts_label = pprof_utils.get_label_with_key(profile.string_table, sample, "end_timestamp_ns")
        assert ts_label is not None, "Heap sample missing 'end_timestamp_ns' label (birth timestamp)"
        assert ts_label.num > 0, f"Birth timestamp should be positive, got {ts_label.num}"
    del live_objects


# ---------------------------------------------------------------------------
# "allocator domain" label tests
# ---------------------------------------------------------------------------

# Key and values emitted by Datadog::Sample::push_allocator_domain. Kept as
# literals here so the test fails if the exported names ever change; downstream
# tooling filters profiles on exactly these strings.
ALLOCATOR_DOMAIN_KEY = "allocator domain"
ALLOCATOR_DOMAIN_OBJ = "obj"
ALLOCATOR_DOMAIN_MEM = "mem"


class _Blob:
    """Instances come from PyObject_Malloc, i.e. PYMEM_DOMAIN_OBJ."""

    __slots__ = ("payload",)


def _make_obj_domain_objects(count: int) -> object:
    """Allocate count instances through PYMEM_DOMAIN_OBJ and return the last one.

    Deliberately avoids keeping them in a container: a list's ob_item array and
    a dict's key table are allocated with PyMem_Malloc (PYMEM_DOMAIN_MEM), which
    would make the domain attributed to this frame ambiguous.
    """
    last: object = None
    for _ in range(count):
        last = _Blob()
    return last


# Subprocess: this test's assertion depends on PYMEM_DOMAIN_MEM never having
# been installed by ANY earlier test in the process (it asserts the domain
# label set is exactly {"obj"}, not a subset). Several other tests in this
# file legitimately enable mem_domain, and pytest-randomly does not guarantee
# this test runs before them, so it must run in its own process to avoid
# being polluted by test order.
@pytest.mark.subprocess()
def test_allocator_domain_label_obj_when_mem_domain_disabled() -> None:
    """With mem_domain off, every allocation sample is still labelled, and always with "obj".

    Labelling is unconditional so that A/B runs (mem_domain off vs on) can be
    compared by filtering on the same label rather than on its absence.
    """
    from pathlib import Path
    import tempfile

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector import memalloc
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.test_memalloc import ALLOCATOR_DOMAIN_KEY
    from tests.profiling.collector.test_memalloc import ALLOCATOR_DOMAIN_OBJ
    from tests.profiling.collector.test_memalloc import _make_obj_domain_objects
    from tests.profiling.collector.test_memalloc import _setup_profiling_prelude

    output_filename: str = _setup_profiling_prelude(Path(tempfile.mkdtemp()), "test_allocator_domain_obj_only")

    mc: memalloc.MemoryCollector = memalloc.MemoryCollector(heap_sample_size=1024, mem_domain_enabled=False)
    obj: object
    with mc:
        obj = _make_obj_domain_objects(50_000)
        mc.snapshot()

    ddup.upload()

    profile = pprof_utils.parse_newest_profile(output_filename)
    samples = pprof_utils.get_samples_with_value_type(profile, "alloc-space")
    assert len(samples) > 0, "Expected alloc-space samples from OBJ-domain allocations"

    values = pprof_utils.get_label_str_values(profile, samples, ALLOCATOR_DOMAIN_KEY)
    assert "" not in values, "Every allocation sample must carry the allocator domain label"
    assert set(values) == {ALLOCATOR_DOMAIN_OBJ}, (
        f"Only OBJ-domain hooks are installed, so no other domain value is possible, got {sorted(set(values))}"
    )

    del obj


@pytest.mark.skipif(not PY_312_OR_ABOVE, reason="MEM-domain hooks are only installed on Python 3.12+")
@pytest.mark.subprocess()
def test_mem_domain_not_tracked_after_restart_without_it() -> None:
    from pathlib import Path
    import tempfile
    import tracemalloc

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector import _memalloc
    from ddtrace.profiling.collector import memalloc
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.test_memalloc import ALLOCATOR_DOMAIN_KEY
    from tests.profiling.collector.test_memalloc import ALLOCATOR_DOMAIN_OBJ
    from tests.profiling.collector.test_memalloc import _make_mem_domain_object
    from tests.profiling.collector.test_memalloc import _make_obj_domain_objects
    from tests.profiling.collector.test_memalloc import _setup_profiling_prelude

    output_filename = _setup_profiling_prelude(Path(tempfile.mkdtemp()), "test_mem_domain_not_tracked_after_restart")

    _memalloc.start(32, 1024, True)  # installs the MEM hooks
    tracemalloc.start()  # on top of the MEM hooks, so they stay installed after stop()
    _memalloc.stop()
    mc = memalloc.MemoryCollector(heap_sample_size=1024, mem_domain_enabled=False)
    with mc:
        mem_obj = _make_mem_domain_object(16 * 1024 * 1024)
        obj = _make_obj_domain_objects(50_000)
        mc.snapshot()

    ddup.upload()

    profile = pprof_utils.parse_newest_profile(output_filename)
    samples = pprof_utils.get_samples_with_value_type(profile, "alloc-space")
    values = pprof_utils.get_label_str_values(profile, samples, ALLOCATOR_DOMAIN_KEY)
    assert set(values) == {ALLOCATOR_DOMAIN_OBJ}, f"Expected only OBJ-domain samples, got {sorted(set(values))}"

    del mem_obj, obj


@pytest.mark.skipif(not PY_312_OR_ABOVE, reason="MEM-domain hooks are only installed on Python 3.12+")
def test_allocator_domain_label_distinguishes_obj_and_mem(tmp_path: Path) -> None:
    """With mem_domain on, MEM allocations are labelled "mem" and OBJ ones "obj"."""
    output_filename: str = _setup_profiling_prelude(tmp_path, "test_allocator_domain_obj_and_mem")

    mc: memalloc.MemoryCollector = memalloc.MemoryCollector(heap_sample_size=64 * 1024, mem_domain_enabled=True)
    mem_obj: object
    obj: object
    with mc:
        obj = _make_obj_domain_objects(200_000)
        mem_obj = _make_mem_domain_object(16 * 1024 * 1024)
        mc.snapshot()

    ddup.upload()

    profile = pprof_utils.parse_newest_profile(output_filename)
    samples = pprof_utils.get_samples_with_value_type(profile, "alloc-space")
    assert len(samples) > 0, "Expected alloc-space samples"

    values = pprof_utils.get_label_str_values(profile, samples, ALLOCATOR_DOMAIN_KEY)
    assert "" not in values, "Every allocation sample must carry the allocator domain label"
    assert set(values) <= {ALLOCATOR_DOMAIN_OBJ, ALLOCATOR_DOMAIN_MEM}, (
        f"Unexpected allocator domain values: {sorted(set(values))}"
    )

    # The 16 MB allocation inside _make_mem_domain_object goes through the MEM
    # domain, so samples attributed to that frame must include MEM ones.
    mem_frame_values = pprof_utils.get_label_str_values_for_function(
        profile, samples, ALLOCATOR_DOMAIN_KEY, "_make_mem_domain_object"
    )
    assert ALLOCATOR_DOMAIN_MEM in mem_frame_values, (
        f"Samples from _make_mem_domain_object should include a MEM-domain one, got {sorted(set(mem_frame_values))}"
    )

    # _make_obj_domain_objects only allocates plain instances, so it must be
    # attributed to the OBJ domain and never to MEM.
    obj_frame_values = pprof_utils.get_label_str_values_for_function(
        profile, samples, ALLOCATOR_DOMAIN_KEY, "_make_obj_domain_objects"
    )
    assert obj_frame_values, "Expected alloc-space samples attributed to _make_obj_domain_objects"
    assert set(obj_frame_values) == {ALLOCATOR_DOMAIN_OBJ}, (
        f"_make_obj_domain_objects allocates in the OBJ domain only, got {sorted(set(obj_frame_values))}"
    )

    del mem_obj, obj


@pytest.mark.skipif(not PY_312_OR_ABOVE, reason="MEM-domain hooks are only installed on Python 3.12+")
@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_HEAP_SAMPLE_SIZE=str(512 * 1024),
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_mem_domain_ga_default_on",
        # None pops inherited values so this child sees the GA default, not a parent false.
        DD_PROFILING_MEMORY_MEM_DOMAIN_ENABLED=None,
    )
)
def test_mem_domain_enabled_by_default_on_profiler() -> None:
    """GA contract: Profiler() with no MEM env or kwarg must sample PYMEM_DOMAIN_MEM."""
    import os

    from ddtrace.profiling.collector import memalloc
    from ddtrace.profiling.profiler import Profiler
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.test_memalloc import ALLOCATOR_DOMAIN_KEY
    from tests.profiling.collector.test_memalloc import ALLOCATOR_DOMAIN_MEM
    from tests.profiling.collector.test_memalloc import _make_mem_domain_object

    assert os.environ.get("DD_PROFILING_MEMORY_MEM_DOMAIN_ENABLED") is None

    pprof_prefix: str = os.environ["DD_PROFILING_OUTPUT_PPROF"]
    output_filename: str = pprof_prefix + "." + str(os.getpid())

    p: Profiler = Profiler()
    mem_collectors: list[memalloc.MemoryCollector] = [
        col for col in p._profiler._collectors if isinstance(col, memalloc.MemoryCollector)
    ]
    assert mem_collectors, "Profiler() must install MemoryCollector by default"
    assert mem_collectors[0].mem_domain_enabled is True

    p.start()
    mem_obj: object = _make_mem_domain_object(16 * 1024 * 1024)
    p.stop()

    # Quoted: this body is exec'd as a subprocess module without
    # `from __future__ import annotations`, and pprof_pb2 is pyi-only.
    profile: "pprof_pb2.Profile" = pprof_utils.parse_newest_profile(output_filename)
    samples: "list[pprof_pb2.Sample]" = pprof_utils.get_samples_with_value_type(profile, "alloc-space")
    assert samples, "Expected alloc-space samples"
    mem_frame_values: list[str] = pprof_utils.get_label_str_values_for_function(
        profile, samples, ALLOCATOR_DOMAIN_KEY, "_make_mem_domain_object"
    )
    assert ALLOCATOR_DOMAIN_MEM in mem_frame_values, (
        f"GA default must label MEM-domain allocations, got {sorted(set(mem_frame_values))}"
    )
    del mem_obj


@pytest.mark.skipif(not PY_312_OR_ABOVE, reason="MEM-domain hooks are only installed on Python 3.12+")
def test_allocator_domain_label_on_live_heap_samples(tmp_path: Path) -> None:
    """The label survives on pooled tracebacks that are re-exported as live heap samples."""
    output_filename: str = _setup_profiling_prelude(tmp_path, "test_allocator_domain_heap")

    mc: memalloc.MemoryCollector = memalloc.MemoryCollector(heap_sample_size=256 * 1024, mem_domain_enabled=True)
    obj: object
    with mc:
        obj = _make_mem_domain_object(16 * 1024 * 1024)
        mc.snapshot()

    ddup.upload()

    profile = pprof_utils.parse_newest_profile(output_filename)
    samples = pprof_utils.get_samples_with_value_type(profile, "heap-space")
    assert len(samples) > 0, "Expected heap-space samples"

    values = pprof_utils.get_label_str_values_for_function(
        profile, samples, ALLOCATOR_DOMAIN_KEY, "_make_mem_domain_object"
    )
    assert values, "Expected heap-space samples attributed to _make_mem_domain_object"
    assert ALLOCATOR_DOMAIN_MEM in values, (
        f"Live heap samples must keep the allocator domain label, got {sorted(set(values))}"
    )

    del obj


@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_memalloc_does_not_accumulate_after_stop",
        DD_PROFILING_HEAP_SAMPLE_SIZE="64",
        # Long enough that the scheduler never flushes on its own, so each upload below
        # comes from a Profiler.stop() and nothing else.
        DD_PROFILING_UPLOAD_INTERVAL="600",
    ),
    err=None,
)
def test_memalloc_does_not_accumulate_after_stop() -> None:
    """Stopping a Profiler must leave memalloc nothing to record into."""
    import json
    import os

    import pytest

    from ddtrace.profiling.collector import _memalloc
    from ddtrace.profiling.profiler import Profiler
    from tests.profiling.collector import pprof_utils

    # The three allocation phases of the test.
    def _allocate_while_running() -> list[object]:
        return [object() for _ in range(2000)]

    def _allocate_while_stopped() -> list[object]:
        return [object() for _ in range(2000)]

    def _allocate_after_restart() -> list[object]:
        return [object() for _ in range(2000)]

    pprof_prefix = os.environ["DD_PROFILING_OUTPUT_PPROF"]
    output_filename = pprof_prefix + "." + str(os.getpid())

    p = Profiler()
    p.start()
    held_while_running = _allocate_while_running()
    p.stop()

    # Sanity check: the heap tracker really was accumulating these allocations, so their
    # absence from the second upload means something.
    profile = pprof_utils.parse_newest_profile(output_filename)
    heap_samples = pprof_utils.get_samples_with_value_type(profile, "heap-space")
    assert pprof_utils.get_samples_with_function(profile, heap_samples, "_allocate_while_running"), (
        "No live heap sample was attributed to _allocate_while_running, so this test cannot "
        "tell a torn-down heap tracker apart from one that never sampled"
    )

    metadata_files = pprof_utils.get_internal_metadata_files(output_filename)
    assert metadata_files, "Expected an internal_metadata.json file next to the profile"
    with open(metadata_files[-1]) as fp:
        assert json.load(fp)["heap_tracker_count"] > 0

    # Stop disables tracking, destroys the heap tracker and clears the enabled flag in one go,
    # and heap() is the flag's only Python-visible probe. Its refusal to run means any hooks
    # left installed have no tracker to write into.
    with pytest.raises(RuntimeError, match="the memalloc module was not started"):
        _memalloc.heap()

    held_while_stopped = _allocate_while_stopped()

    # A fresh profiler re-initializes memalloc from scratch, and its stop flushes the alloc
    # samples and exports the live heap. That upload is where anything recorded during the
    # stopped window, or carried over from the first tracker, would surface.
    p2 = Profiler()
    p2.start()
    held_after_restart = _allocate_after_restart()
    p2.stop()

    profile = pprof_utils.parse_newest_profile(output_filename)
    for phase, held in (
        ("_allocate_while_stopped", held_while_stopped),
        ("_allocate_while_running", held_while_running),
    ):
        leaked = pprof_utils.get_samples_with_function(profile, profile.sample, phase)
        assert not leaked, (
            f"{len(leaked)} sample(s) attributed to {phase} reached the next upload, so memalloc "
            f"kept recording across the stop ({len(held)} objects still held)"
        )

    assert pprof_utils.get_samples_with_function(profile, profile.sample, "_allocate_after_restart"), (
        f"The restarted profiler recorded none of its own {len(held_after_restart)} allocations, "
        "so the two absences checked above prove nothing"
    )

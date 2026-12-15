import sys
from typing import Optional

import pytest


@pytest.mark.subprocess(env={"DD_PROFILING_STACK_GC_ENABLED": "true", "PYTHONFAULTHANDLER": "1"})
def test_gc_callback_lifecycle_is_idempotent_and_preserves_user_callbacks() -> None:
    import gc
    import pathlib
    import sys
    import tempfile

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector import stack
    from tests.profiling.collector.stack.gc_utils import ddtrace_gc_callbacks

    pprof_prefix = str(pathlib.Path(tempfile.mkdtemp()) / "test_gc_callback_lifecycle")
    ddup.config(env="test", service="test_gc_callback_lifecycle", version="1.0", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    def user_callback(phase: str, info: dict[str, int]) -> None:
        pass

    gc.callbacks.append(user_callback)
    try:
        for _ in range(2):
            collector = stack.StackCollector()
            collector.start()
            if sys.version_info < (3, 15):
                assert len(ddtrace_gc_callbacks(gc)) == 1
            else:
                assert not ddtrace_gc_callbacks(gc)
            assert user_callback in gc.callbacks

            collector.stop()
            assert not ddtrace_gc_callbacks(gc)
            assert user_callback in gc.callbacks
    finally:
        gc.callbacks.remove(user_callback)


@pytest.mark.subprocess(env={"DD_PROFILING_STACK_GC_ENABLED": "false", "PYTHONFAULTHANDLER": "1"})
def test_gc_callback_is_not_installed_when_disabled() -> None:
    import gc
    import pathlib
    import tempfile

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector import stack
    from tests.profiling.collector.stack.gc_utils import ddtrace_gc_callbacks

    pprof_prefix = str(pathlib.Path(tempfile.mkdtemp()) / "test_gc_callback_disabled")
    ddup.config(env="test", service="test_gc_callback_disabled", version="1.0", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    with stack.StackCollector():
        assert not ddtrace_gc_callbacks(gc)


@pytest.mark.skipif(sys.platform != "linux" or sys.version_info >= (3, 15), reason="fallback callback startup test")
@pytest.mark.subprocess(env={"PYTHONFAULTHANDLER": "1"}, err=None)
def test_gc_callback_is_removed_when_native_sampler_start_fails() -> None:
    import gc
    import pathlib
    import resource
    import tempfile

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import stack
    from tests.profiling.collector.stack.gc_utils import ddtrace_gc_callbacks

    pprof_prefix = str(pathlib.Path(tempfile.mkdtemp()) / "test_gc_callback_failed_start")
    ddup.config(env="test", service="test_gc_callback_failed_start", version="1.0", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    _, hard_limit = resource.getrlimit(resource.RLIMIT_STACK)
    # pthread_attr_setstacksize accepts this page-aligned value, but pthread_create
    # cannot reserve an exabyte-sized virtual address range and returns failure.
    resource.setrlimit(resource.RLIMIT_STACK, (1 << 60, hard_limit))
    stack.set_gc_enabled(True)
    started = stack.start()
    if started:
        stack.stop()

    assert started is False
    assert not ddtrace_gc_callbacks(gc)


@pytest.mark.subprocess(
    env={
        "DD_PROFILING_STACK_GC_ENABLED": "true",
        "_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0",
        "_DD_PROFILING_STACK_MAX_THREADS": "0",
    }
)
def test_gc_frame_precedes_triggering_frame_and_is_limited_to_collecting_thread() -> None:
    import _thread
    import gc
    import os
    import pathlib
    import tempfile
    import threading
    import time
    from typing import Optional

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector import stack
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.stack.gc_utils import gc_samples
    from tests.profiling.collector.stack.gc_utils import slow_cyclic_collection

    # Only the worker's explicit collection should produce GC samples, including
    # while the collector starts and imports modules on the main thread.
    gc.disable()

    test_name = "test_gc_frame_precedes_triggering_frame"
    pprof_prefix = str(pathlib.Path(tempfile.mkdtemp()) / test_name)
    output_filename = pprof_prefix + "." + str(os.getpid())

    ddup.config(env="test", service=test_name, version="1.0", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    collecting_thread: dict[str, Optional[int]] = {"id": None}

    def collect_cycles() -> None:
        collecting_thread["id"] = _thread.get_ident()
        slow_cyclic_collection()

    stop = threading.Event()

    def non_collecting_worker() -> None:
        while not stop.is_set():
            time.sleep(0.01)

    other = threading.Thread(target=non_collecting_worker, name="non-collecting-thread")
    collecting = threading.Thread(target=collect_cycles, name="collecting-thread")

    with stack.StackCollector():
        other.start()
        collecting.start()
        collecting.join(timeout=5)
        stop.set()
        other.join(timeout=5)

    assert not collecting.is_alive()
    ddup.upload()

    profile = pprof_utils.parse_newest_profile(output_filename)
    samples = gc_samples(profile, pprof_utils)
    assert samples

    for sample in samples:
        thread_id = pprof_utils.get_label_with_key(profile.string_table, sample, "thread id")
        thread_name = pprof_utils.get_label_with_key(profile.string_table, sample, "thread name")
        assert thread_id is not None and thread_id.num == collecting_thread["id"]
        assert thread_name is not None and profile.string_table[thread_name.str] == "collecting-thread"

        locations = [pprof_utils.get_location_from_id(profile, location_id) for location_id in sample.location_id]
        gc_index = next(i for i, location in enumerate(locations) if location.function_name == "Garbage collection")
        assert locations[gc_index].filename == "<runtime>"
        assert locations[gc_index].line_no == 0

        # Locations are leaf-to-root: the collection runs underneath the gc.collect call that
        # started it, so the native frame (Python 3.12+) never renders below the GC frame.
        assert all(location.function_name != "gc.collect" for location in locations[:gc_index])
        callers = [location.function_name for location in locations[gc_index + 1 :]]
        if callers and callers[0] == "gc.collect":
            callers = callers[1:]
        assert callers and callers[0].endswith("slow_cyclic_collection")

        raw_gc_location = pprof_utils.get_location_with_id(profile, sample.location_id[gc_index])
        assert raw_gc_location.address == 0


@pytest.mark.subprocess(
    env={
        "DD_PROFILING_STACK_GC_ENABLED": "false",
        "_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0",
        "_DD_PROFILING_STACK_MAX_THREADS": "0",
    }
)
def test_disabled_profile_has_no_gc_frame() -> None:
    import os
    import pathlib
    import tempfile

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector import stack
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.stack.gc_utils import gc_samples
    from tests.profiling.collector.stack.gc_utils import slow_cyclic_collection

    test_name = "test_disabled_profile_has_no_gc_frame"
    pprof_prefix = str(pathlib.Path(tempfile.mkdtemp()) / test_name)
    output_filename = pprof_prefix + "." + str(os.getpid())

    ddup.config(env="test", service=test_name, version="1.0", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    with stack.StackCollector():
        slow_cyclic_collection()

    ddup.upload()
    profile = pprof_utils.parse_newest_profile(output_filename)
    assert not gc_samples(profile, pprof_utils)


@pytest.mark.subprocess(
    env={
        "DD_PROFILING_STACK_GC_ENABLED": "true",
        "_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0",
        "_DD_PROFILING_STACK_MAX_THREADS": "1",
    }
)
def test_gc_frame_survives_thread_reservoir_sampling() -> None:
    import os
    import pathlib
    import tempfile

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector import stack
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.stack.gc_utils import gc_samples
    from tests.profiling.collector.stack.gc_utils import slow_cyclic_collection

    test_name = "test_gc_frame_survives_thread_reservoir_sampling"
    pprof_prefix = str(pathlib.Path(tempfile.mkdtemp()) / test_name)
    output_filename = pprof_prefix + "." + str(os.getpid())

    ddup.config(env="test", service=test_name, version="1.0", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    with stack.StackCollector():
        slow_cyclic_collection(1.5)

    ddup.upload()
    profile = pprof_utils.parse_newest_profile(output_filename)
    assert gc_samples(profile, pprof_utils)


@pytest.mark.subprocess(
    env={
        "DD_PROFILING_STACK_GC_ENABLED": "true",
        "_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0",
        "_DD_PROFILING_STACK_MAX_THREADS": "0",
    }
)
def test_gc_frame_is_limited_to_on_cpu_asyncio_task() -> None:
    import asyncio
    import gc
    import os
    import pathlib
    import tempfile

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.service import ServiceStatus
    from ddtrace.profiling.collector import stack
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.stack.gc_utils import gc_samples
    from tests.profiling.collector.stack.gc_utils import slow_cyclic_collection

    # Prevent automatic generational collections from producing GC samples outside the
    # collecting task; those samples would render via the thread-stack fallback and
    # miss the "task name" label the assertions below rely on.
    gc.disable()

    test_name = "test_gc_frame_is_limited_to_on_cpu_asyncio_task"
    pprof_prefix = str(pathlib.Path(tempfile.mkdtemp()) / test_name)
    output_filename = pprof_prefix + "." + str(os.getpid())

    ddup.config(env="test", service=test_name, version="1.0", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    async def suspended_task(ready: asyncio.Event, stop: asyncio.Event) -> None:
        ready.set()
        await stop.wait()

    async def collecting_task(collector: stack.StackCollector) -> None:
        slow_cyclic_collection()
        # Stop before this task returns so the lock-free sampler cannot
        # combine a GC thread stack with task state from after an event-loop switch.
        collector.stop()

    async def workload(collector: stack.StackCollector) -> None:
        ready = asyncio.Event()
        stop = asyncio.Event()
        suspended = asyncio.create_task(suspended_task(ready, stop), name="suspended-task")
        await ready.wait()
        collecting = asyncio.create_task(collecting_task(collector), name="collecting-task")
        await collecting
        stop.set()
        await suspended

    collector = stack.StackCollector()
    collector.start()
    try:
        asyncio.run(workload(collector))
    finally:
        if collector.status is ServiceStatus.RUNNING:
            collector.stop()

    ddup.upload()
    profile = pprof_utils.parse_newest_profile(output_filename)
    samples = gc_samples(profile, pprof_utils)
    assert samples
    for sample in samples:
        task_name = pprof_utils.get_label_with_key(profile.string_table, sample, "task name")
        assert task_name is not None
        assert profile.string_table[task_name.str] == "collecting-task"


@pytest.mark.subprocess(
    env={
        "DD_PROFILING_STACK_GC_ENABLED": "true",
        "_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0",
        "_DD_PROFILING_STACK_MAX_THREADS": "0",
    }
)
def test_gc_frame_survives_collection_started_by_a_coroutine() -> None:
    import asyncio
    import gc
    import os
    import pathlib
    import tempfile

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector import stack
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.stack.gc_utils import gc_sample_task_names
    from tests.profiling.collector.stack.gc_utils import gc_samples
    from tests.profiling.collector.stack.gc_utils import slow_cyclic_collection_coroutine

    # Disable automatic GC so only the explicit collecting task can generate these samples.
    gc.disable()

    test_name = "test_gc_frame_survives_coroutine_collection"
    pprof_prefix = str(pathlib.Path(tempfile.mkdtemp()) / test_name)
    output_filename = pprof_prefix + "." + str(os.getpid())

    ddup.config(env="test", service=test_name, version="1.0", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    # The collection starts in the coroutine's own frame, which is both the on-CPU frame and a
    # Task frame. The Task frame replaces its thread-stack counterpart, so it has to carry the
    # GC marker itself.
    async def workload() -> None:
        collecting = asyncio.create_task(slow_cyclic_collection_coroutine(), name="collecting-task")
        await collecting

    with stack.StackCollector():
        asyncio.run(workload())

    ddup.upload()
    profile = pprof_utils.parse_newest_profile(output_filename)
    samples = gc_samples(profile, pprof_utils)
    assert samples
    # Thread-stack fallback samples can lack a task label. Still require GC to reach
    # the collecting task and never another named task.
    assert gc_sample_task_names(profile, pprof_utils, samples) == {"collecting-task"}


@pytest.mark.subprocess(
    env={
        "DD_PROFILING_STACK_GC_ENABLED": "true",
        "_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0",
        "_DD_PROFILING_STACK_MAX_THREADS": "0",
    }
)
def test_gc_frame_is_dropped_from_linked_parent_task() -> None:
    import asyncio
    import os
    import pathlib
    import tempfile

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector import stack
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.stack.gc_utils import gc_samples
    from tests.profiling.collector.stack.gc_utils import slow_cyclic_collection_coroutine

    test_name = "test_gc_frame_is_dropped_from_linked_parent_task"
    pprof_prefix = str(pathlib.Path(tempfile.mkdtemp()) / test_name)
    output_filename = pprof_prefix + "." + str(os.getpid())

    ddup.config(env="test", service=test_name, version="1.0", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    async def suspended_task(stop: asyncio.Event) -> None:
        await stop.wait()

    async def workload() -> None:
        stop = asyncio.Event()
        children = [
            asyncio.create_task(suspended_task(stop), name="suspended-child-1"),
            asyncio.create_task(suspended_task(stop), name="suspended-child-2"),
        ]
        gathered = asyncio.gather(*children)
        await slow_cyclic_collection_coroutine()
        stop.set()
        await gathered

    with stack.StackCollector():
        asyncio.run(workload())

    ddup.upload()
    profile = pprof_utils.parse_newest_profile(output_filename)
    for sample in gc_samples(profile, pprof_utils):
        function_names = [
            pprof_utils.get_location_from_id(profile, location_id).function_name for location_id in sample.location_id
        ]
        assert not any(name.endswith("slow_cyclic_collection_coroutine") for name in function_names)


@pytest.mark.subprocess(
    env={
        "DD_PROFILING_STACK_GC_ENABLED": "true",
        "_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0",
        "_DD_PROFILING_STACK_MAX_THREADS": "0",
    }
)
def test_gc_frame_is_dropped_when_no_leaf_task_is_on_cpu() -> None:
    import asyncio
    import os
    import pathlib
    import tempfile

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector import stack
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.stack.gc_utils import busy_cyclic_collection
    from tests.profiling.collector.stack.gc_utils import gc_samples

    test_name = "test_gc_frame_is_dropped_without_on_cpu_leaf"
    pprof_prefix = str(pathlib.Path(tempfile.mkdtemp()) / test_name)
    output_filename = pprof_prefix + "." + str(os.getpid())

    ddup.config(env="test", service=test_name, version="1.0", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    async def suspended_task(stop: asyncio.Event) -> None:
        await stop.wait()

    # The collection runs in an event-loop callback while every leaf task is suspended.
    # It must not be attached to a suspended task or emitted as a taskless sample.
    async def workload() -> None:
        stop = asyncio.Event()
        suspended = asyncio.create_task(suspended_task(stop), name="suspended-task")
        await asyncio.sleep(0)
        asyncio.get_running_loop().call_soon(busy_cyclic_collection)
        await asyncio.sleep(1.5)
        stop.set()
        await suspended

    with stack.StackCollector():
        asyncio.run(workload())

    ddup.upload()
    profile = pprof_utils.parse_newest_profile(output_filename)
    for sample in gc_samples(profile, pprof_utils):
        function_names = [
            pprof_utils.get_location_from_id(profile, location_id).function_name for location_id in sample.location_id
        ]
        assert not any(name.endswith("busy_cyclic_collection") for name in function_names)


@pytest.mark.skipif(sys.platform == "win32" or sys.version_info >= (3, 15), reason="fallback callback fork test")
@pytest.mark.subprocess(
    env={
        "DD_PROFILING_STACK_GC_ENABLED": "true",
        "_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0",
        "_DD_PROFILING_STACK_MAX_THREADS": "0",
    },
    err=None,
)
def test_gc_fallback_clears_stale_frame_after_fork_without_duplicate_callback() -> None:
    import gc
    import os
    import pathlib
    import tempfile
    import time

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector import stack
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.stack.gc_utils import ddtrace_gc_callbacks
    from tests.profiling.collector.stack.gc_utils import gc_samples

    test_name = "test_gc_fallback_clears_stale_frame_after_fork"
    tmp_path = pathlib.Path(tempfile.mkdtemp())
    pprof_prefix = str(tmp_path / test_name)

    gc.disable()
    ddup.config(env="test", service=test_name, version="1.0", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    collector = stack.StackCollector()
    collector.start()
    callbacks = ddtrace_gc_callbacks(gc)
    assert len(callbacks) == 1
    callbacks[0]("start", {})  # Simulate a collection active at the instant of fork.

    pid = os.fork()
    if pid == 0:
        try:
            assert len(ddtrace_gc_callbacks(gc)) == 1
            child_prefix = str(tmp_path / (test_name + "_child"))
            child_output = child_prefix + "." + str(os.getpid())
            ddup.config(env="test", service=test_name, version="1.0", output_filename=child_prefix)
            ddup.start()
            ddup.upload()

            time.sleep(0.5)
            collector.stop()
            ddup.upload()

            profile = pprof_utils.parse_newest_profile(child_output)
            assert not gc_samples(profile, pprof_utils)
        except Exception:
            import traceback

            traceback.print_exc()
            os._exit(1)
        os._exit(0)

    _, status = os.waitpid(pid, 0)
    callbacks[0]("stop", {})
    collector.stop()
    gc.enable()
    assert os.waitstatus_to_exitcode(status) == 0


@pytest.mark.parametrize(
    "task_names, expected",
    (
        ([], set()),
        ([None], set()),
        (["collecting-task"], {"collecting-task"}),
        ([None, "collecting-task"], {"collecting-task"}),
        ([None, "collecting-task", "suspended-task"], {"collecting-task", "suspended-task"}),
    ),
)
def test_gc_sample_task_names_preserves_named_tasks(task_names: list[Optional[str]], expected: set[str]) -> None:
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.stack.gc_utils import gc_sample_task_names

    profile = pprof_utils.pprof_pb2.Profile()
    string_table = ("", "task name", "collecting-task", "suspended-task")
    profile.string_table.extend(string_table)
    for task_name in task_names:
        sample = profile.sample.add()
        if task_name is not None:
            label = sample.label.add()
            label.key = 1
            label.str = string_table.index(task_name)

    assert gc_sample_task_names(profile, pprof_utils, profile.sample) == expected

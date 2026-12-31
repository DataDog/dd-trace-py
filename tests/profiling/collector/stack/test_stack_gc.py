import pytest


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
    from tests.profiling.collector.stack.gc_utils import gc_sample_task_names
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
    # The collecting Task is on CPU, so it is not taken as the children's parent and may have its own GC samples.
    # The suspended children never get the GC frame.
    task_names = gc_sample_task_names(profile, pprof_utils, gc_samples(profile, pprof_utils))
    assert task_names.isdisjoint({"suspended-child-1", "suspended-child-2"}), task_names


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
    # It belongs to the thread's sample, never to a suspended task.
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
    thread_samples = 0
    for sample in gc_samples(profile, pprof_utils):
        function_names = [
            pprof_utils.get_location_from_id(profile, location_id).function_name for location_id in sample.location_id
        ]
        if any(name.endswith("busy_cyclic_collection") for name in function_names):
            assert pprof_utils.get_label_with_key(profile.string_table, sample, "task name") is None
            thread_samples += 1
    assert thread_samples

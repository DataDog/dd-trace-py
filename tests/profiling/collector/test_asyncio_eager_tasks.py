import sys

import pytest


@pytest.mark.skipif(sys.version_info < (3, 12), reason="eager tasks require Python 3.12+")
@pytest.mark.subprocess(
    env={
        "DD_PROFILING_OUTPUT_PPROF": "/tmp/test_asyncio_eager_task_first_step",
        "_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0",
        # Timestamps let the test group samples by sampling tick.
        "DD_PROFILING_TIMELINE_ENABLED": "1",
    },
    # child: the eager child does the work.
    # grandchild: the eager child creates an eager grandchild, which does the work.
    # CREATOR=awaited: the creator is a normally scheduled task, awaited by a suspended main task.
    parametrize={"WORKER": ["child", "grandchild"], "CREATOR": ["root", "awaited"]},
    err=None,
)
def test_asyncio_eager_task_first_step_is_sampled_once() -> None:
    """Sample an eager task's first step once, as the innermost eager task, with the whole thread stack."""
    import asyncio
    from collections import Counter
    import os
    import time

    from ddtrace.profiling import profiler
    from tests.profiling.collector import pprof_utils

    worker = os.environ["WORKER"]
    awaited = os.environ["CREATOR"] == "awaited"
    task_ids: dict[str, int] = {}
    # On Python 3.12, loop.create_task names a factory's Task only after its eager step, so record the name it has
    # during the step.
    task_names: dict[str, str] = {}

    def eager_step_work() -> None:
        deadline = time.thread_time_ns() + 400_000_000
        while time.thread_time_ns() < deadline:
            pass

    async def eager_grandchild() -> None:
        task_ids["grandchild"] = id(asyncio.current_task())
        task_names["grandchild"] = asyncio.current_task().get_name()  # type: ignore[union-attr]
        eager_step_work()

    async def eager_child() -> None:
        task_ids["child"] = id(asyncio.current_task())
        task_names["child"] = asyncio.current_task().get_name()  # type: ignore[union-attr]
        if worker == "grandchild":
            await asyncio.create_task(eager_grandchild())
        else:
            eager_step_work()

    async def creator() -> None:
        task_ids["creator"] = id(asyncio.current_task())
        task_names["creator"] = asyncio.current_task().get_name()  # type: ignore[union-attr]
        loop = asyncio.get_running_loop()
        loop.set_task_factory(asyncio.eager_task_factory)  # type: ignore[attr-defined]
        try:
            await asyncio.create_task(eager_child())
        finally:
            loop.set_task_factory(None)

    async def main() -> None:
        await asyncio.create_task(creator())

    p = profiler.Profiler()
    p.start()
    asyncio.run(main() if awaited else creator())
    p.stop()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    wall_samples = pprof_utils.get_samples_with_value_type(profile, "wall-time")
    samples = pprof_utils.get_samples_with_function(profile, wall_samples, "eager_step_work")

    assert samples
    # Every sample from one sampling tick of a thread has the same timestamp. A second sample in a tick would count
    # that tick's wall and CPU time twice.
    samples_per_tick = Counter(
        (
            pprof_utils.get_num_label(profile, sample, "thread id"),
            pprof_utils.get_num_label(profile, sample, "end_timestamp_ns"),
        )
        for sample in samples
    )
    assert set(samples_per_tick.values()) == {1}, samples_per_tick
    # The innermost eager task owns the step. Its creators are also running, and must not get their own copies of the
    # sample. The sampler reads the thread while it runs, so the sample at the end of the step may already see the
    # step's task as finished, and carry its creator's labels.
    owner = worker
    owner_samples = [
        sample for sample in samples if pprof_utils.get_num_label(profile, sample, "task id") == task_ids[owner]
    ]
    assert len(samples) - len(owner_samples) <= 1, Counter(
        pprof_utils.get_num_label(profile, sample, "task id") for sample in samples
    )
    owner_names = Counter(pprof_utils.get_str_label(profile, sample, "task name") for sample in owner_samples)
    assert set(owner_names) == {task_names[owner]}, owner_names
    # A suspended task awaiting the creator is not on the thread stack. It must still be stitched in.
    functions = ["eager_step_work", "eager_grandchild", "eager_child", "creator", "main"]
    if worker == "child":
        functions.remove("eager_grandchild")
    if not awaited:
        functions.remove("main")
    for sample in samples:
        # The eager task's frames are on the thread stack once. They must not be repeated from its coroutine stack.
        names = Counter(
            pprof_utils.get_location_from_id(profile, location_id).function_name for location_id in sample.location_id
        )
        if pprof_utils.get_num_label(profile, sample, "task id") == task_ids[owner]:
            pprof_utils.assert_sample_has_locations(
                profile,
                sample,
                [pprof_utils.StackLocation(function_name=name, filename="", line_no=-1) for name in functions],
            )
            assert all(names[name] == 1 for name in functions), names
        else:
            # The one tolerated sample from the end of the step can carry the creator's labels after the eager task's
            # frame chain has already been cleared. It can lose frames from that chain, but must not repeat them.
            assert all(names[name] <= 1 for name in functions), names


@pytest.mark.skipif(sys.version_info < (3, 12), reason="eager tasks require Python 3.12+")
@pytest.mark.subprocess(
    env={
        "DD_PROFILING_OUTPUT_PPROF": "/tmp/test_asyncio_eager_task_step_edges",
        "_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0",
        # Timestamps let the test group samples by sampling tick.
        "DD_PROFILING_TIMELINE_ENABLED": "1",
    },
    err=None,
)
def test_asyncio_eager_task_step_edges_are_sampled_once() -> None:
    """Sample a tick once, with its whole stack, even when an eager step starts or ends while the sampler reads it."""
    import asyncio
    from collections import Counter
    import os
    import time

    from ddtrace.profiling import profiler
    from tests.profiling.collector import pprof_utils

    def eager_step_work() -> None:
        deadline = time.thread_time_ns() + 200_000
        while time.thread_time_ns() < deadline:
            pass

    async def eager_child() -> None:
        eager_step_work()

    # Many short steps, so that many ticks land on the edge of a step.
    async def creator() -> None:
        loop = asyncio.get_running_loop()
        loop.set_task_factory(asyncio.eager_task_factory)  # type: ignore[attr-defined]
        try:
            for _ in range(10000):
                await asyncio.create_task(eager_child())
        finally:
            loop.set_task_factory(None)

    # main is suspended, so the sampler must stitch it in from the task graph.
    async def main() -> None:
        await asyncio.create_task(creator())

    p = profiler.Profiler()
    p.start()
    asyncio.run(main())
    p.stop()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    wall_samples = pprof_utils.get_samples_with_value_type(profile, "wall-time")
    samples = pprof_utils.get_samples_with_function(profile, wall_samples, "eager_step_work")

    assert samples
    samples_per_tick = Counter(
        (
            pprof_utils.get_num_label(profile, sample, "thread id"),
            pprof_utils.get_num_label(profile, sample, "end_timestamp_ns"),
        )
        for sample in samples
    )
    assert set(samples_per_tick.values()) == {1}, {tick: n for tick, n in samples_per_tick.items() if n > 1}
    # Each task sample must hold eager_child, creator and main once, even when a step ends mid-sample. Samples without
    # a task name are plain thread samples. A step that ends while the thread stack is copied can tear the copy, so
    # allow two broken samples.
    task_samples = [sample for sample in samples if pprof_utils.get_str_label(profile, sample, "task name") is not None]
    assert task_samples
    broken = []
    for sample in task_samples:
        names = [
            pprof_utils.get_location_from_id(profile, location_id).function_name for location_id in sample.location_id
        ]
        if any(names.count(name) != 1 for name in ("eager_child", "creator", "main")):
            broken.append(names)
    assert len(broken) <= 2, (len(broken), len(samples), broken)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="eager tasks require Python 3.12+")
@pytest.mark.subprocess(
    env={
        "DD_PROFILING_OUTPUT_PPROF": "/tmp/test_asyncio_eager_task_recursive",
        "_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0",
        # Room for every nested worker's frames.
        "DD_PROFILING_MAX_FRAMES": "256",
    },
    err=None,
)
def test_asyncio_recursive_eager_tasks_are_sampled_as_the_innermost() -> None:
    """Sample nested eager steps of one coroutine function, all paused at the same instruction, as the innermost."""
    import asyncio
    from collections import Counter
    import os
    import time

    from ddtrace.profiling import profiler
    from tests.profiling.collector import pprof_utils

    # Deep enough that the eager task set's iteration order does not put the innermost task first by chance.
    depth = 8
    task_ids: list[int] = []

    def eager_step_work() -> None:
        deadline = time.thread_time_ns() + 400_000_000
        while time.thread_time_ns() < deadline:
            pass

    # Every outer worker is paused at the same call to dispatch, so their frames look the same.
    def dispatch(n: int) -> None:
        if n:
            asyncio.create_task(worker(n - 1))
        else:
            eager_step_work()

    async def worker(n: int) -> None:
        task_ids.append(id(asyncio.current_task()))
        dispatch(n)

    async def creator() -> None:
        loop = asyncio.get_running_loop()
        loop.set_task_factory(asyncio.eager_task_factory)  # type: ignore[attr-defined]
        try:
            await asyncio.create_task(worker(depth))
        finally:
            loop.set_task_factory(None)

    p = profiler.Profiler()
    p.start()
    asyncio.run(creator())
    p.stop()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    wall_samples = pprof_utils.get_samples_with_value_type(profile, "wall-time")
    samples = pprof_utils.get_samples_with_function(profile, wall_samples, "eager_step_work")

    assert samples
    owners = Counter(pprof_utils.get_num_label(profile, sample, "task id") for sample in samples)
    # The sampler reads the thread while it runs, so the sample at the end of the step may carry another task's labels.
    assert len(samples) - owners[task_ids[-1]] <= 1, (owners, task_ids)
    for sample in samples:
        names = Counter(
            pprof_utils.get_location_from_id(profile, location_id).function_name for location_id in sample.location_id
        )
        assert names["worker"] == depth + 1 and names["creator"] == 1, names


@pytest.mark.skipif(sys.version_info < (3, 12), reason="eager tasks require Python 3.12+")
@pytest.mark.subprocess(
    env={
        "DD_PROFILING_OUTPUT_PPROF": "/tmp/test_asyncio_eager_task_deep",
        "_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0",
        "DD_PROFILING_MAX_FRAMES": "2048",
        # Timestamps let the test order samples by sampling tick.
        "DD_PROFILING_TIMELINE_ENABLED": "1",
    },
    err=None,
)
def test_asyncio_nested_eager_tasks_past_the_frame_limit_keep_the_awaiting_task() -> None:
    """Stitch in the task awaiting the creator when the stack below an eager task is too deep to walk in one go."""
    import asyncio
    import os
    import sys
    import time

    from ddtrace.internal.datadog.profiling import stack
    from ddtrace.profiling import profiler
    from tests.profiling.collector import pprof_utils

    sys.setrecursionlimit(4000)
    # Hold the inner task, so that no later task reuses its address, which is its task id.
    inner_tasks: list[asyncio.Task[None]] = []

    async def eager_inner() -> None:
        inner_tasks.append(asyncio.current_task())  # type: ignore[arg-type]
        deadline = time.thread_time_ns() + 400_000_000
        while time.thread_time_ns() < deadline:
            pass
        # Wait for the tick in progress to finish, and take no more, before the tasks below return. A later tick could
        # see them half finished.
        assert stack.pause_sampling() is True

    # Deep enough that both the thread stack read and a frame chain walk from the inner task stop before the creator.
    # The inner task starts at full depth, so no sample of it is taken while the stack grows or shrinks.
    def below_grandchild(depth: int) -> None:
        if depth:
            below_grandchild(depth - 1)
            return
        asyncio.create_task(eager_inner())

    async def eager_grandchild() -> None:
        below_grandchild(2000)

    async def eager_child() -> None:
        await asyncio.create_task(eager_grandchild())

    def above_creator(depth: int) -> "asyncio.Task[None]":
        if depth:
            return above_creator(depth - 1)
        return asyncio.create_task(eager_child())

    async def creator() -> None:
        loop = asyncio.get_running_loop()
        loop.set_task_factory(asyncio.eager_task_factory)  # type: ignore[attr-defined]
        try:
            await above_creator(80)
        finally:
            loop.set_task_factory(None)

    # main is suspended, so the sampler must stitch it in from the task graph.
    async def main() -> None:
        await asyncio.create_task(creator())

    p = profiler.Profiler()
    p.start()
    asyncio.run(main())
    p.stop()
    # Nothing awaits the inner task, so raise a failed pause from it here.
    inner_tasks[0].result()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    wall_samples = pprof_utils.get_samples_with_value_type(profile, "wall-time")

    def tick(sample: pprof_utils.pprof_pb2.Sample) -> int:
        timestamp = pprof_utils.get_num_label(profile, sample, "end_timestamp_ns")
        assert timestamp is not None
        return timestamp

    samples = [
        sample for sample in wall_samples if pprof_utils.get_num_label(profile, sample, "task id") == id(inner_tasks[0])
    ]
    assert samples
    # The sampler takes one tick at a time, so only the first tick that sees the inner task running can have read the
    # thread stack before the inner task started. Skip it.
    first_tick = min(tick(sample) for sample in samples)
    samples = [sample for sample in samples if tick(sample) != first_tick]
    assert samples
    broken = []
    for sample in samples:
        names = [
            pprof_utils.get_location_from_id(profile, location_id).function_name for location_id in sample.location_id
        ]
        if names.count("main") != 1:
            broken.append(names)
    assert not broken, (len(broken), len(samples), broken[:3])


@pytest.mark.skipif(sys.version_info < (3, 12), reason="eager tasks require Python 3.12+")
@pytest.mark.xfail(
    sys.version_info >= (3, 14),
    strict=True,
    reason="3.14 native eager tasks are not in asyncio's eager task set, and nothing else marks a lone eager step",
)
@pytest.mark.subprocess(
    env={
        "DD_PROFILING_OUTPUT_PPROF": "/tmp/test_asyncio_eager_task_callback",
        "_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0",
    },
    err=None,
)
def test_asyncio_eager_task_started_by_callback_keeps_the_thread_stack() -> None:
    """Sample an eager task started by a plain callback, the only running task, with the callback's frame."""
    import asyncio
    from collections import Counter
    import os
    import time

    from ddtrace.profiling import profiler
    from tests.profiling.collector import pprof_utils

    task_ids: list[int] = []

    def eager_step_work() -> None:
        deadline = time.thread_time_ns() + 400_000_000
        while time.thread_time_ns() < deadline:
            pass

    async def eager_child() -> None:
        task_ids.append(id(asyncio.current_task()))
        eager_step_work()

    async def main() -> None:
        loop = asyncio.get_running_loop()
        done = loop.create_future()

        def callback() -> None:
            loop.set_task_factory(asyncio.eager_task_factory)  # type: ignore[attr-defined]
            try:
                task = loop.create_task(eager_child())
            finally:
                loop.set_task_factory(None)
            task.add_done_callback(lambda _: done.set_result(None))

        loop.call_soon(callback)
        await done

    p = profiler.Profiler()
    p.start()
    asyncio.run(main())
    p.stop()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    wall_samples = pprof_utils.get_samples_with_value_type(profile, "wall-time")
    samples = pprof_utils.get_samples_with_function(profile, wall_samples, "eager_step_work")

    assert samples
    owners = Counter(pprof_utils.get_num_label(profile, sample, "task id") for sample in samples)
    # The sampler reads the thread while it runs, so the sample at the end of the step may see the task as finished.
    assert len(samples) - owners[task_ids[0]] <= 1, (owners, task_ids)
    for sample in samples:
        names = Counter(
            pprof_utils.get_location_from_id(profile, location_id).function_name for location_id in sample.location_id
        )
        # The callback's frame is on the thread stack below the eager step. The eager coroutine must not repeat.
        assert names["main.<locals>.callback"] == 1 and names["eager_child"] == 1, names

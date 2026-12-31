import sys

import pytest


@pytest.mark.skipif(sys.version_info < (3, 14), reason="CPython records the awaiting Tasks from 3.14")
@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_asyncio_gather_started_before_profiler",
        _DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED="0",
    ),
    err=None,
)
def test_asyncio_gather_started_before_profiler() -> None:
    import asyncio
    import os

    from ddtrace.internal.datadog.profiling import stack
    from ddtrace.profiling import profiler
    from tests.profiling.collector import pprof_utils

    assert stack.is_available, stack.failure_msg
    p = profiler.Profiler()

    async def child() -> None:
        await asyncio.sleep(1)

    async def parent() -> None:
        task = asyncio.create_task(child(), name="gather-child")
        gathering = asyncio.gather(task)
        # No hook sees the gather: the sampler must find the parent from CPython's record alone. Start once the
        # parent awaits, as a parent that is running is not stitched below the child.
        asyncio.get_running_loop().call_soon(p.start)
        await gathering

    try:
        asyncio.run(parent())
    finally:
        p.stop()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    samples = [
        sample
        for sample in pprof_utils.get_samples_with_label_key(profile, "task name")
        if pprof_utils.get_str_label(profile, sample, "task name") == "gather-child"
    ]
    assert samples
    # Every sample of the child, not only one, has its parent below it.
    orphans = [sample for sample in samples if not pprof_utils._sample_has_function_name(profile, sample, "parent")]
    assert not orphans, f"{len(orphans)} of {len(samples)} child samples have no parent frame"
    pprof_utils.assert_profile_has_sample(
        profile,
        samples,
        expected_sample=pprof_utils.StackEvent(
            task_name="gather-child",
            locations=[
                pprof_utils.StackLocation(function_name="sleep", filename="", line_no=-1),
                pprof_utils.StackLocation(function_name="child", filename="", line_no=-1),
                pprof_utils.StackLocation(function_name="parent", filename="", line_no=-1),
            ],
        ),
        print_samples_on_failure=True,
    )


@pytest.mark.skipif(sys.version_info < (3, 14), reason="CPython records the awaiting Tasks from 3.14")
@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_asyncio_gather_caller_runs_before_awaiting",
        _DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED="0",
    ),
    err=None,
)
def test_asyncio_gather_caller_runs_before_awaiting() -> None:
    import asyncio
    import os
    import time

    from ddtrace.internal.datadog.profiling import stack
    from ddtrace.profiling import profiler
    from tests.profiling.collector import pprof_utils

    assert stack.is_available, stack.failure_msg
    p = profiler.Profiler()

    async def child() -> None:
        await asyncio.sleep(1)

    def spin() -> None:
        end = time.monotonic() + 0.5
        while time.monotonic() < end:
            pass

    async def parent() -> None:
        task = asyncio.create_task(child(), name="gather-child")
        gathering = asyncio.gather(task)
        await asyncio.sleep(0)
        # CPython records parent as awaiting the child already, but parent runs until it awaits.
        p.start()
        spin()
        await gathering

    try:
        asyncio.run(parent())
    finally:
        p.stop()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    samples = pprof_utils.get_samples_with_label_key(profile, "task name")
    spinning = [sample for sample in samples if pprof_utils._sample_has_function_name(profile, sample, "spin")]
    assert spinning
    child_names = [
        pprof_utils.get_str_label(profile, sample, "task name")
        for sample in spinning
        if pprof_utils.get_str_label(profile, sample, "task name") == "gather-child"
    ]
    # The child sleeps: the parent's running frames are not part of its samples.
    assert not child_names, f"{len(child_names)} of {len(spinning)} spin samples are labeled with the child"


@pytest.mark.skipif(sys.version_info < (3, 14), reason="CPython records the awaiting Tasks from 3.14")
@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_asyncio_tasks_waiting_on_each_other",
        _DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED="0",
    ),
    err=None,
)
def test_asyncio_tasks_waiting_on_each_other() -> None:
    import asyncio
    import os

    from ddtrace.internal.datadog.profiling import stack
    from ddtrace.profiling import profiler
    from tests.profiling.collector import pprof_utils

    assert stack.is_available, stack.failure_msg
    p = profiler.Profiler()

    async def main() -> None:
        first = asyncio.current_task()
        assert first is not None
        first.set_name("cycle-first")

        async def second() -> None:
            await asyncio.wait([first], timeout=0.8)

        task = asyncio.create_task(second(), name="cycle-second")
        # Both wait edges exist when the profiler starts.
        asyncio.get_running_loop().call_later(0.05, p.start)
        await asyncio.wait([task], timeout=1)

    try:
        asyncio.run(main())
    finally:
        p.stop()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    task_names = set(pprof_utils.get_label_str_values(profile, profile.sample, "task name"))
    # Each Task waits on the other, so the cycle leaves no leaf unless the sampler breaks it.
    assert task_names & {"cycle-first", "cycle-second"}, task_names

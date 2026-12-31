import pytest


@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_asyncio_run_frames_captured",
    ),
    err=None,
)
def test_asyncio_run_frames_captured() -> None:
    """
    Regression test for bug where asyncio frames were not captured when using asyncio.run().

    The bug was caused by upper_python_stack_size defaulting to 0 when the "_run" frame
    was not found in the Python stack. This caused start_index = python_stack.size() - 0,
    which meant the loop to add frames never executed.
    """
    import asyncio
    import os
    import sys

    from ddtrace.internal.datadog.profiling import stack
    from ddtrace.profiling import profiler
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.test_utils import async_run

    assert stack.is_available, stack.failure_msg

    p = profiler.Profiler()
    p.start()

    async def my_coroutine(n: float) -> None:
        await asyncio.sleep(n)

    async def main() -> None:
        # Give the profiler some time to start up
        await asyncio.sleep(0.5)

        execution_time_sec = 2.0

        short_task = asyncio.create_task(my_coroutine(execution_time_sec / 2), name="short_task")

        # asyncio.gather will automatically wrap my_coroutine into a Task
        await asyncio.gather(short_task, my_coroutine(execution_time_sec))

    async_run(main())

    p.stop()

    output_filename = os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid())
    profile = pprof_utils.parse_newest_profile(output_filename)

    # Get samples with task_name - this is the key check
    samples = pprof_utils.get_samples_with_label_key(profile, "task name")
    assert len(samples) > 0, "No task names found - asyncio task tracking failed!"

    use_uvloop = os.environ.get("USE_UVLOOP", "0") == "1"

    # uvloop uses a C-based event loop that doesn't go through Python's BaseEventLoop methods
    # so we only expect these frames when NOT using uvloop
    if use_uvloop:
        event_loop_frames = []
    else:
        # Task samples stop at _run_once: the selector wait below it goes to the thread sample.
        base_event_loop_prefix = "BaseEventLoop." if sys.version_info >= (3, 11) else ""
        event_loop_frames = [
            pprof_utils.StackLocation(function_name=f"{base_event_loop_prefix}_run_once", filename="", line_no=-1),
            pprof_utils.StackLocation(function_name=f"{base_event_loop_prefix}run_forever", filename="", line_no=-1),
            pprof_utils.StackLocation(
                function_name=f"{base_event_loop_prefix}run_until_complete", filename="", line_no=-1
            ),
        ]

    def loc(f_name: str, filename: str = "", line_no: int = -1) -> pprof_utils.StackLocation:
        return pprof_utils.StackLocation(function_name=f_name, filename=filename, line_no=line_no)

    # Check that we have main -> sleep (the one where we wait for the Profiler to be ready)
    pprof_utils.assert_profile_has_sample(
        profile,
        samples,
        expected_sample=pprof_utils.StackEvent(
            thread_name="MainThread",
            task_name="Task-1",
            locations=[
                loc("sleep"),
                loc("main", filename="test_asyncio_idle.py", line_no=main.__code__.co_firstlineno + 2),
            ]
            + event_loop_frames
            + ([loc("Runner.run")] if sys.version_info >= (3, 11) else [])
            + [loc("run")],
        ),
        print_samples_on_failure=True,
    )

    # Check that we have (asyncio) -> main -> my_coroutine -> sleep
    pprof_utils.assert_profile_has_sample(
        profile,
        samples,
        expected_sample=pprof_utils.StackEvent(
            thread_name="MainThread",
            task_name="short_task",
            locations=[
                loc("sleep"),
                loc(
                    my_coroutine.__name__,
                    filename="test_asyncio_idle.py",
                    line_no=my_coroutine.__code__.co_firstlineno + 1,
                ),
                loc("main", filename="test_asyncio_idle.py", line_no=main.__code__.co_firstlineno + 9),
            ]
            + event_loop_frames
            + ([loc("Runner.run")] if sys.version_info >= (3, 11) else [])
            + [loc("run")],
        ),
        print_samples_on_failure=True,
    )

    # Check that we have (asyncio) -> main -> my_coroutine -> sleep
    pprof_utils.assert_profile_has_sample(
        profile,
        samples,
        expected_sample=pprof_utils.StackEvent(
            thread_name="MainThread",
            locations=[
                loc("sleep"),
                loc(
                    my_coroutine.__name__,
                    filename="test_asyncio_idle.py",
                    line_no=my_coroutine.__code__.co_firstlineno + 1,
                ),
                loc("main", filename="test_asyncio_idle.py", line_no=main.__code__.co_firstlineno + 9),
            ]
            + event_loop_frames
            + ([loc("Runner.run")] if sys.version_info >= (3, 11) else [])
            + [loc("run")],
        ),
        print_samples_on_failure=True,
    )


@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_asyncio_loop_work_outside_tasks",
        _DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED="0",
    ),
    err=None,
)
def test_asyncio_loop_work_outside_tasks_is_a_thread_sample() -> None:
    """Work on a loop thread while no task runs goes to thread samples, and never to a pending task's samples."""
    import asyncio
    import os
    import time

    from ddtrace.profiling import profiler
    from tests.profiling.collector import pprof_utils

    def spin(seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            pass

    def callback(loop: asyncio.AbstractEventLoop, end: float) -> None:
        spin(0.02)
        if time.monotonic() < end:
            loop.call_later(0.03, callback, loop, end)

    def between_runs() -> None:
        spin(0.5)

    async def pending() -> None:
        await asyncio.sleep(10)

    async def main() -> None:
        loop = asyncio.get_running_loop()
        loop.call_soon(callback, loop, time.monotonic() + 1)
        await asyncio.sleep(1.2)

    p = profiler.Profiler()
    p.start()
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    task = loop.create_task(pending(), name="pending")
    loop.run_until_complete(main())
    # The loop is not running, but the pending task still exists.
    between_runs()
    task.cancel()
    try:
        loop.run_until_complete(task)
    except asyncio.CancelledError:
        pass
    loop.close()
    p.stop()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    samples = [
        sample
        for sample in pprof_utils.get_samples_with_value_type(profile, "wall-time")
        if pprof_utils.get_str_label(profile, sample, "thread name") == "MainThread"
    ]

    def functions(sample) -> set:
        return {
            pprof_utils.get_location_from_id(profile, location_id).function_name.rpartition(".")[2]
            for location_id in sample.location_id
        }

    thread_samples = [s for s in samples if pprof_utils.get_str_label(profile, s, "task name") is None]
    task_samples = [s for s in samples if pprof_utils.get_str_label(profile, s, "task name") is not None]
    assert task_samples
    for name in ("callback", "between_runs"):
        assert any(name in functions(s) for s in thread_samples), name
    for sample in task_samples:
        assert not functions(sample) & {"callback", "between_runs", "spin", "select"}, functions(sample)

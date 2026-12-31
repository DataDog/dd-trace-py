import pytest

from tests.profiling.collector import test_utils


@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_asyncio_loop_without_set_event_loop",
        _DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED="0",
    ),
    err=None,
)
def test_asyncio_loop_without_set_event_loop() -> None:
    import asyncio
    import os
    import threading

    from ddtrace.internal.datadog.profiling import stack
    from ddtrace.profiling import profiler
    from tests.profiling.collector import pprof_utils

    assert stack.is_available, stack.failure_msg

    async def unset_worker() -> None:
        await asyncio.sleep(1)

    async def unset_main(prefix: str) -> None:
        await asyncio.gather(*(asyncio.create_task(unset_worker(), name=f"{prefix}-{i}") for i in range(2)))

    def run_unset_loop(prefix: str) -> None:
        # The loop runs without set_event_loop, so only the running loop tells the profiler about it.
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(unset_main(prefix))
        finally:
            loop.close()

    p = profiler.Profiler()
    p.start()
    try:
        # On the main thread, with another loop set and not running.
        asyncio.set_event_loop(asyncio.new_event_loop())
        run_unset_loop("main-unset")

        # On a thread that never sets a loop.
        thread = threading.Thread(target=run_unset_loop, args=("thread-unset",))
        thread.start()
        thread.join()
    finally:
        p.stop()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    task_names = set(pprof_utils.get_label_str_values(profile, profile.sample, "task name"))
    for prefix in ("main-unset", "thread-unset"):
        assert {f"{prefix}-0", f"{prefix}-1"} <= task_names, task_names
        pprof_utils.assert_profile_has_sample(
            profile,
            [s for s in profile.sample if pprof_utils.get_str_label(profile, s, "task name") == f"{prefix}-0"],
            expected_sample=pprof_utils.StackEvent(
                task_name=f"{prefix}-0",
                locations=[
                    pprof_utils.StackLocation(function_name="unset_worker", filename="", line_no=-1),
                ],
            ),
            print_samples_on_failure=True,
        )


@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_asyncio_running_loop_keeps_tracking",
        _DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED="0",
    ),
    err=None,
)
def test_asyncio_running_loop_keeps_tracking() -> None:
    import asyncio
    import gc
    import os
    import weakref

    from ddtrace.internal.datadog.profiling import stack
    from ddtrace.profiling import profiler
    from tests.profiling.collector import pprof_utils

    assert stack.is_available, stack.failure_msg

    async def worker(name: str) -> None:
        asyncio.current_task().set_name(name)
        await asyncio.sleep(0.3)

    async def outer_main(other: asyncio.AbstractEventLoop) -> None:
        await worker("BEFORE")
        # Neither a rejected nested run nor a loop set while this one runs replaces the running loop.
        try:
            other.run_forever()
        except RuntimeError:
            pass
        await worker("AFTER-NESTED")
        asyncio.set_event_loop(other)
        await worker("AFTER-SET")

    p = profiler.Profiler()
    p.start()
    other = asyncio.new_event_loop()
    outer = asyncio.new_event_loop()
    try:
        outer.run_until_complete(outer_main(other))
    finally:
        p.stop()
        outer.close()
        asyncio.set_event_loop(None)
        other.close()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    task_names = set(pprof_utils.get_label_str_values(profile, profile.sample, "task name"))
    assert {"BEFORE", "AFTER-NESTED", "AFTER-SET"} <= task_names, task_names

    # The profiler does not keep a loop alive once it is replaced.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    ref = weakref.ref(loop)
    loop.close()
    asyncio.set_event_loop_policy(None)
    del loop
    gc.collect()
    assert ref() is None


@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_asyncio_profiler_started_inside_running_loop",
        _DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED="0",
    ),
    err=None,
)
def test_asyncio_profiler_started_inside_running_loop() -> None:
    import asyncio
    import os

    from ddtrace.internal.datadog.profiling import stack
    from ddtrace.profiling import profiler
    from tests.profiling.collector import pprof_utils

    assert stack.is_available, stack.failure_msg
    p = profiler.Profiler()

    async def worker() -> None:
        await asyncio.sleep(0.5)

    async def main() -> None:
        p.start()
        await asyncio.gather(*(asyncio.create_task(worker(), name=f"inside-{i}") for i in range(2)))

    try:
        asyncio.run(main())
    finally:
        p.stop()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    task_names = set(pprof_utils.get_label_str_values(profile, profile.sample, "task name"))
    assert {"inside-0", "inside-1"} <= task_names, task_names


@pytest.mark.skipif(not test_utils.uvloop_available(), reason="uvloop is not installed in this environment")
@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_asyncio_uvloop_made_while_stdlib_loop_runs",
        _DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED="0",
    ),
    err=None,
)
def test_asyncio_uvloop_made_while_stdlib_loop_runs() -> None:
    import asyncio
    import os
    import time

    import uvloop

    from ddtrace.internal.datadog.profiling import stack
    from ddtrace.profiling import profiler
    from tests.profiling.collector import pprof_utils

    assert stack.is_available, stack.failure_msg
    p = profiler.Profiler()
    p.start()

    def sync_leaf() -> None:
        time.sleep(0.5)

    async def task_body() -> None:
        # An idle uvloop must not change how the running stdlib loop's tasks are unwound.
        uvloop.new_event_loop().close()
        sync_leaf()

    async def main() -> None:
        await asyncio.create_task(task_body(), name="stdlib-task")

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(main())
    finally:
        loop.close()
        p.stop()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    samples = [
        sample
        for sample in pprof_utils.get_samples_with_label_key(profile, "task name")
        if pprof_utils.get_str_label(profile, sample, "task name") == "stdlib-task"
    ]
    assert samples
    assert any(pprof_utils._sample_has_function_name(profile, sample, "sync_leaf") for sample in samples)


@pytest.mark.skipif(not test_utils.uvloop_available(), reason="uvloop is not installed in this environment")
@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_asyncio_uvloop_profiling_disabled",
        DD_PROFILING_STACK_UVLOOP="false",
        _DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED="0",
    ),
    err=None,
)
def test_asyncio_uvloop_profiling_disabled() -> None:
    import os
    import time

    import uvloop

    from ddtrace.internal.datadog.profiling import stack
    from ddtrace.profiling import profiler
    from tests.profiling.collector import pprof_utils

    assert stack.is_available, stack.failure_msg
    p = profiler.Profiler()
    p.start()

    def sync_leaf() -> None:
        time.sleep(0.5)

    async def main() -> None:
        sync_leaf()

    try:
        uvloop.run(main())
    finally:
        p.stop()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    # With uvloop profiling off, the thread is sampled as a plain thread.
    assert any(pprof_utils._sample_has_function_name(profile, sample, "sync_leaf") for sample in profile.sample)

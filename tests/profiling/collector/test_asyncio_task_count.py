import sys

import pytest


@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_asyncio_task_count",
        DD_PROFILING_UPLOAD_INTERVAL="1",
    ),
    err=None,
)
def test_asyncio_task_count_present() -> None:
    """Asyncio diagnostics report initialization, a tracked loop, active tasks, and 3.14+ task-list offsets."""
    import asyncio
    import json
    import os
    import sys
    import time

    from ddtrace.internal.datadog.profiling.stack import _stack
    from ddtrace.profiling import profiler
    from ddtrace.trace import tracer
    from tests.profiling.collector import pprof_utils

    async def worker() -> None:
        await asyncio.sleep(0.5)

    async def main() -> None:
        tasks = [asyncio.create_task(worker(), name=f"worker-{i}") for i in range(10)]
        await asyncio.gather(*tasks)

    p = profiler.Profiler(tracer=tracer)
    p.start()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    # Run multiple rounds to ensure tasks are active during profiling
    for _ in range(4):
        loop.run_until_complete(main())
    time.sleep(1)
    p.stop()

    output_filename = os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid())
    files = pprof_utils.get_internal_metadata_files(output_filename)
    assert files, "Expected at least one internal_metadata.json file"

    # Offsets stay published for the process lifetime once discovered, so the test hook reads the reported values.
    expected_offsets = _stack._asyncio_task_lists()[:2]

    found_initialized = False
    found_loop = False
    found_positive = False
    found_runtime_offsets = False
    for f in files:
        with open(f) as fp:
            metadata = json.load(fp)
        if metadata.get("asyncio_initialized"):
            found_initialized = True
        if metadata.get("asyncio_loop_tracked"):
            found_loop = True
        if "asyncio_task_count" in metadata:
            assert isinstance(metadata["asyncio_task_count"], int)
            assert metadata["asyncio_task_count"] >= 0
            if metadata["asyncio_task_count"] > 0:
                found_positive = True
        if metadata.get("asyncio_runtime_offsets_discovered"):
            reported_offsets = (
                metadata["asyncio_interpreter_tasks_head_offset"],
                metadata["asyncio_thread_tasks_head_offset"],
            )
            assert reported_offsets == expected_offsets
            found_runtime_offsets = True

    assert found_initialized, "Expected asyncio initialization to be reported"
    assert found_loop, "Expected at least one tracked asyncio loop"
    assert found_positive, "Expected at least one metadata file with asyncio_task_count > 0"
    if sys.version_info >= (3, 14):
        assert found_runtime_offsets, "Expected Python 3.14 asyncio runtime offsets to be discovered"


@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_asyncio_task_count_run_teardown",
    ),
    err=None,
)
def test_asyncio_task_count_survives_run_teardown() -> None:
    """asyncio_task_count reflects the peak even after asyncio.run() tears down the loop.

    There may be sampling cycles that observe 0 tasks when other samples in the same profiling interval
    have a higher count. With a plain-assignment setter, the final 0 overwrote the real count captured while the
    loop was live, so the uploaded profile reported asyncio_task_count: 0 when it should have been the peak.
    """
    import asyncio
    import json
    import os
    import time

    from ddtrace.profiling import profiler
    from ddtrace.trace import tracer
    from tests.profiling.collector import pprof_utils

    NUM_WORKERS = 10
    EXPECTED_PEAK = NUM_WORKERS + 1

    async def worker() -> None:
        await asyncio.sleep(0.5)

    async def main() -> None:
        tasks = [asyncio.create_task(worker(), name=f"worker-{i}") for i in range(NUM_WORKERS)]
        await asyncio.gather(*tasks)

    p = profiler.Profiler(tracer=tracer)
    p.start()

    # use the workload that calls asyncio.run() that clears the event loop on exit.
    for _ in range(4):
        asyncio.run(main())

    # Keep profiling after the loop is gone so several idle cycles (0 tasks) fire.
    time.sleep(1)
    p.stop()

    output_filename = os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid())
    files = pprof_utils.get_internal_metadata_files(output_filename)
    assert files, "Expected internal_metadata.json file"

    peak = 0
    for f in files:
        with open(f) as fp:
            metadata = json.load(fp)
        peak = max(peak, metadata.get("asyncio_task_count", 0))

    assert peak == EXPECTED_PEAK, f"Expected asyncio_task_count == {EXPECTED_PEAK}, found {peak}"


# Known bug before Python 3.14: the sampler finds tasks by copying the table of the asyncio task WeakSet, and
# MirrorSet::create (echion mirrors.cc) rejects tables of 65,536 slots or more. About 19.7k live tasks grow the table to
# 131,072 slots and sets never shrink, so from then on get_all_tasks fails on every sample and ThreadInfo::unwind
# discards the error: task profiling stays blind for the life of the process, silently. Python 3.14+ finds native
# tasks through linked lists instead.
# When fixed, delete this comment and the xfail marker, and turn the pytest.xfail() below into an assert.
@pytest.mark.xfail(
    sys.version_info < (3, 14),
    strict=True,
    raises=(),  # only the pytest.xfail() below counts; any other failure is a real failure
    reason="once the asyncio task WeakSet's table reaches 65,536 slots, no task is sampled for the rest of the process",
)
@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_asyncio_tasks_sampled_after_task_spike",
        _DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED="false",
    ),
    out=None,
    err=None,
)
def test_asyncio_tasks_sampled_after_task_spike() -> None:
    """Tasks must still be sampled after a spike of live tasks is over."""
    import asyncio
    import os
    import sys

    import pytest

    from ddtrace.profiling import profiler
    from ddtrace.trace import tracer
    from tests.profiling.collector import pprof_utils

    async def wait_for(future: "asyncio.Future[None]") -> None:
        await future

    async def main() -> None:
        loop = asyncio.get_running_loop()
        spike_over = loop.create_future()
        spike = [loop.create_task(wait_for(spike_over)) for _ in range(25_000)]
        await asyncio.sleep(0)
        spike_over.set_result(None)
        await asyncio.gather(*spike)
        del spike

        await asyncio.gather(*(asyncio.create_task(asyncio.sleep(1), name=f"after-spike-{i}") for i in range(50)))

    p = profiler.Profiler(tracer=tracer)
    p.start()
    asyncio.run(main())
    p.stop()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    task_names = pprof_utils.get_label_str_values(
        profile, pprof_utils.get_samples_with_label_key(profile, "task name"), "task name"
    )
    sampled = sum(name.startswith("after-spike-") for name in task_names)
    message = f"no sample of the 50 tasks created after the spike, {len(task_names)} samples of other tasks"
    if sys.version_info < (3, 14) and sampled == 0:
        pytest.xfail(message)
    assert sampled > 0, message

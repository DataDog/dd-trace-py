import pytest


@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_sample_count",
        DD_PROFILING_UPLOAD_INTERVAL="1",  # Upload every second
    ),
    err=None,
)
def test_sample_count() -> None:
    import asyncio
    import json
    import os
    import time
    import uuid

    from ddtrace import ext
    from ddtrace.profiling import profiler
    from ddtrace.trace import tracer
    from tests.profiling.collector import pprof_utils

    sleep_time = 0.2
    loop_run_time = 2

    async def stuff() -> None:
        start_time = time.time()
        while time.time() < start_time + loop_run_time:
            await asyncio.sleep(sleep_time)

        await asyncio.get_running_loop().run_in_executor(executor=None, func=lambda: time.sleep(1))

    async def hello() -> tuple[asyncio.Task[None], asyncio.Task[None]]:
        t1 = asyncio.create_task(stuff(), name="sleep 1")
        t2 = asyncio.create_task(stuff(), name="sleep 2")
        await stuff()
        return (t1, t2)

    resource = str(uuid.uuid4())
    span_type = ext.SpanTypes.WEB

    p = profiler.Profiler(tracer=tracer)
    p.start()
    with tracer.trace("test_asyncio", resource=resource, span_type=span_type):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        maintask = loop.create_task(hello(), name="main")
        loop.run_until_complete(maintask)
    p.stop()

    output_filename = os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid())
    files = pprof_utils.get_internal_metadata_files(output_filename)

    # Check sampling_event_count <= sample_count on the totals, not per file. Each sampling cycle
    # adds 1 to sample_count per thread it samples, then adds 1 to sampling_event_count at the end.
    # An upload between the two puts the cycle's samples in one file and its event in the next. If
    # only the main thread was running, that next file has one more event than samples. Summing
    # the files undoes this split. A cycle can also fail to sample a thread, and the executor
    # threads add enough extra samples to make up for that.
    total_sample_count = 0
    total_sampling_event_count = 0
    found_at_least_one_with_more_samples_than_sampling_events = False
    for i, f in enumerate(files):
        with open(f) as fp:
            internal_metadata = json.load(fp)

            assert internal_metadata is not None
            assert "sample_count" in internal_metadata
            assert "sampling_event_count" in internal_metadata
            if i < len(files) - 1:
                assert internal_metadata["sample_count"] > 0

            total_sample_count += internal_metadata["sample_count"]
            total_sampling_event_count += internal_metadata["sampling_event_count"]

            if internal_metadata["sample_count"] > internal_metadata["sampling_event_count"]:
                found_at_least_one_with_more_samples_than_sampling_events = True

    assert total_sampling_event_count > 0
    assert total_sampling_event_count <= total_sample_count, (total_sampling_event_count, total_sample_count)
    assert found_at_least_one_with_more_samples_than_sampling_events, (
        "Expected at least one file with more samples than sampling events"
    )

import pytest


@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_asyncio_task_link_cap_drops_present",
        DD_PROFILING_UPLOAD_INTERVAL="1",
    ),
    err=None,
)
def test_asyncio_task_link_cap_drops_present() -> None:
    """asyncio_task_link_cap_drops is always emitted (even when 0)."""
    import json
    import os
    import time

    from ddtrace.profiling import profiler
    from ddtrace.trace import tracer
    from tests.profiling.collector import pprof_utils

    p = profiler.Profiler(tracer=tracer)
    p.start()
    time.sleep(2)
    p.stop()

    output_filename = os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid())
    files = pprof_utils.get_internal_metadata_files(output_filename)
    assert files, "Expected at least one internal_metadata.json file"

    sampled_windows = 0
    for f in files:
        with open(f) as fp:
            metadata = json.load(fp)
        # The sampler reports the count at the end of each sampling cycle.
        if metadata["sampling_event_count"] == 0:
            continue
        sampled_windows += 1
        assert "asyncio_task_link_cap_drops" in metadata, f"Missing asyncio_task_link_cap_drops in {f}: {metadata}"
        assert metadata["asyncio_task_link_cap_drops"] == 0, metadata
    assert sampled_windows > 0, files


@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_asyncio_untracked_loop_task_links",
        DD_PROFILING_UPLOAD_INTERVAL="1",
        _DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED="0",
    ),
    err=None,
)
def test_asyncio_untracked_loop_task_links_are_removed() -> None:
    """Links of finished Tasks of an event loop the profiler does not track are removed."""
    import asyncio
    import json
    import os
    import time

    from ddtrace.profiling import profiler
    from ddtrace.trace import tracer
    from tests.profiling.collector import pprof_utils

    # More short-lived Tasks than a link map holds (MAX_TASK_LINKS), so the map would fill up if their links stayed.
    batches = 70
    batch = 1000
    # Keep the finished Tasks so that each has its own address: a Task at the address of a freed one replaces its link.
    finished: list[asyncio.Task[None]] = []

    async def short_lived() -> None:
        pass

    async def main() -> None:
        for _ in range(batches):
            # create_task inside a Task links the new Task to its creator.
            finished.extend(asyncio.create_task(short_lived()) for _ in range(batch))
            await asyncio.sleep(0.01)

    p = profiler.Profiler(tracer=tracer)
    p.start()

    # The loop is never set as the current event loop, so the profiler does not track it.
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(main())
    finally:
        loop.close()
    time.sleep(1.5)
    p.stop()

    output_filename = os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid())
    files = pprof_utils.get_internal_metadata_files(output_filename)
    assert files, "Expected at least one internal_metadata.json file"

    sampled_windows = 0
    for f in files:
        with open(f) as fp:
            metadata = json.load(fp)
        if metadata["sampling_event_count"] == 0:
            continue
        sampled_windows += 1
        assert not metadata.get("asyncio_loop_tracked"), f"Expected no tracked asyncio loop: {metadata}"
        assert metadata["asyncio_task_link_cap_drops"] == 0, metadata
    assert sampled_windows > 0, files

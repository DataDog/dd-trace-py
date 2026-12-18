import pytest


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
    from pathlib import Path

    from ddtrace.profiling import profiler
    from tests.profiling.collector import pprof_utils

    # Keep the finished Tasks so that no Task reuses the address of a freed one, which would replace its link.
    finished: list[asyncio.Task[None]] = []

    async def main() -> None:
        # create_task links each Task to main, more Tasks than a link map holds (MAX_TASK_LINKS).
        for _ in range(70):
            finished.extend(asyncio.create_task(asyncio.sleep(0)) for _ in range(1000))
            await asyncio.sleep(0.01)

    p = profiler.Profiler()
    p.start()
    # The loop is never set as the current event loop, so the profiler does not track it.
    asyncio.new_event_loop().run_until_complete(main())
    p.stop()

    files = pprof_utils.get_internal_metadata_files(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    windows = [m for m in (json.loads(Path(f).read_text()) for f in files) if m["sampling_event_count"]]
    assert windows and not any(m.get("asyncio_loop_tracked") for m in windows), windows
    assert all(m["asyncio_task_link_cap_drops"] == 0 for m in windows), windows

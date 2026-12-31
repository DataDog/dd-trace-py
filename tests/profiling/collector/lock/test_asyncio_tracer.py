"""asyncio lock samples carry the span and endpoint of the tracer given to the collector."""

from __future__ import annotations

import _thread
import asyncio
import glob
import os
import sys
import uuid

import pytest

from ddtrace import ext
from ddtrace.profiling.collector.asyncio import AsyncioBoundedSemaphoreCollector
from ddtrace.profiling.collector.asyncio import AsyncioConditionCollector
from ddtrace.profiling.collector.asyncio import AsyncioLockCollector
from ddtrace.profiling.collector.asyncio import AsyncioSemaphoreCollector
from ddtrace.trace import Tracer
from tests.profiling.collector import pprof_utils
from tests.profiling.collector.lock_utils import get_lock_linenos
from tests.profiling.collector.lock_utils import init_linenos
from tests.profiling.collector.test_utils import async_run
from tests.profiling.collector.test_utils import init_ddup
from tests.profiling.collector.test_utils import upload


init_linenos(__file__)


async def _lock_events(lock_name: str, tracer: Tracer, resource: str, span_type: str) -> int:
    # Read the class after the collector has replaced it.
    lock_class = getattr(asyncio, lock_name)
    lock = lock_class()  # !CREATE! asyncio_tracer_1
    await lock.acquire()  # !ACQUIRE! asyncio_tracer_1
    with tracer.trace("test", resource=resource, span_type=span_type) as t:
        lock2 = lock_class()  # !CREATE! asyncio_tracer_2
        await lock2.acquire()  # !ACQUIRE! asyncio_tracer_2
        lock.release()  # !RELEASE! asyncio_tracer_1
        span_id = t.span_id
    lock2.release()  # !RELEASE! asyncio_tracer_2

    lock_ctx = lock_class()  # !CREATE! asyncio_tracer_3
    async with lock_ctx:  # !ACQUIRE! !RELEASE! asyncio_tracer_3
        pass
    return span_id


# Samples taken in an asyncio task use the task's root coroutine frame, not the caller's frame. Under uvloop that
# root is uvloop's run() wrapper, so the caller, file and line would not be _lock_events.
@pytest.mark.skipif(os.environ.get("USE_UVLOOP", "0") == "1", reason="uvloop's run() wrapper is the task's root frame")
@pytest.mark.parametrize(
    "collector_class,lock_name",
    [
        (AsyncioLockCollector, "Lock"),
        (AsyncioSemaphoreCollector, "Semaphore"),
        (AsyncioBoundedSemaphoreCollector, "BoundedSemaphore"),
        (AsyncioConditionCollector, "Condition"),
    ],
)
def test_lock_events_tracer(collector_class: type, lock_name: str, tracer: Tracer) -> None:
    test_name = "asyncio_lock_events_tracer_" + lock_name
    output_filename = "/tmp/" + test_name + "." + str(os.getpid())
    init_ddup(test_name)
    upload()  # Drop the samples of other tests.

    tracer._endpoint_call_counter_span_processor.enable()
    resource = str(uuid.uuid4())
    span_type = ext.SpanTypes.WEB
    try:
        with collector_class(capture_pct=100, tracer=tracer):
            span_id = async_run(_lock_events(lock_name, tracer, resource, span_type))
        upload(tracer)

        profile = pprof_utils.parse_newest_profile(output_filename)
    finally:
        for f in glob.glob(output_filename + ".*"):
            os.remove(f)

    caller_name = _lock_events.__qualname__ if sys.version_info >= (3, 11) else _lock_events.__name__
    filename = os.path.basename(__file__)
    thread_id = _thread.get_ident()
    linenos_1 = get_lock_linenos("asyncio_tracer_1")
    linenos_2 = get_lock_linenos("asyncio_tracer_2")
    linenos_3 = get_lock_linenos("asyncio_tracer_3", with_stmt=True)
    in_span = dict(span_id=span_id, trace_endpoint=resource, trace_type=span_type)

    pprof_utils.assert_lock_events(
        profile,
        expected_acquire_events=[
            pprof_utils.LockAcquireEvent(
                caller_name=caller_name, filename=filename, linenos=linenos_1, lock_name="lock", thread_id=thread_id
            ),
            pprof_utils.LockAcquireEvent(
                caller_name=caller_name,
                filename=filename,
                linenos=linenos_2,
                lock_name="lock2",
                thread_id=thread_id,
                **in_span,
            ),
            pprof_utils.LockAcquireEvent(
                caller_name=caller_name, filename=filename, linenos=linenos_3, lock_name="lock_ctx", thread_id=thread_id
            ),
        ],
        expected_release_events=[
            pprof_utils.LockReleaseEvent(
                caller_name=caller_name,
                filename=filename,
                linenos=linenos_1,
                lock_name="lock",
                thread_id=thread_id,
                **in_span,
            ),
            pprof_utils.LockReleaseEvent(
                caller_name=caller_name, filename=filename, linenos=linenos_2, lock_name="lock2", thread_id=thread_id
            ),
            pprof_utils.LockReleaseEvent(
                caller_name=caller_name, filename=filename, linenos=linenos_3, lock_name="lock_ctx", thread_id=thread_id
            ),
        ],
    )

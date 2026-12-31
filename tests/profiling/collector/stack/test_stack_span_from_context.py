import os
from typing import Any

import pytest

from ddtrace.internal.native._native import BaseContextProvider
from ddtrace.internal.native._native import DefaultContextProvider
from ddtrace.internal.profiling import tracer_hooks
from ddtrace.trace import Tracer


class _SubclassedProvider(DefaultContextProvider):
    pass


class _OwnStorageProvider(BaseContextProvider):
    def activate(self, ctx: Any) -> None:
        super().activate(ctx)

    def active(self) -> Any:
        return None


@pytest.mark.parametrize(
    "provider,expected",
    [
        (DefaultContextProvider(), True),
        (_SubclassedProvider(), False),
        (_OwnStorageProvider(), False),
    ],
)
def test_provider_keeps_span_in_contextvar(provider: Any, expected: bool) -> None:
    assert tracer_hooks._provider_keeps_span_in_contextvar(provider) is expected


@pytest.mark.parametrize(
    "provider,expected", [(DefaultContextProvider(), [True, False]), (_OwnStorageProvider(), [False])]
)
def test_link_spans_sets_span_from_context(monkeypatch: pytest.MonkeyPatch, provider: Any, expected: list) -> None:
    calls: list = []
    monkeypatch.setattr(tracer_hooks.stack, "set_span_from_context", calls.append)
    tracer = Tracer()
    monkeypatch.setattr(tracer, "context_provider", provider)

    unlink = tracer_hooks.link_spans(tracer)()
    unlink()

    assert calls == expected


def test_link_spans_checks_a_provider_configured_later(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list = []
    monkeypatch.setattr(tracer_hooks.stack, "set_span_from_context", calls.append)
    tracer = Tracer()
    monkeypatch.setattr(tracer, "context_provider", DefaultContextProvider())
    unlink = tracer_hooks.link_spans(tracer)()
    try:
        own_storage = _OwnStorageProvider()
        monkeypatch.setattr(tracer, "context_provider", own_storage)
        own_storage.activate(None)
        own_storage.activate(None)
        default = DefaultContextProvider()
        monkeypatch.setattr(tracer, "context_provider", default)
        default.activate(None)
    finally:
        unlink()

    assert calls == [True, False, True, False]


@pytest.mark.subprocess(
    env={
        "DD_PROFILING_OUTPUT_PPROF": "/tmp/test_stack_thread_sample_takes_current_context_span",
        "_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0",
    },
    err=None,
)
def test_stack_thread_sample_takes_current_context_span() -> None:
    """Label thread samples with the span of the Context the thread runs in, not the span it activated last."""
    import contextvars
    import os
    import time

    from ddtrace.profiling import profiler
    from ddtrace.trace import tracer
    from tests.profiling.collector import pprof_utils

    def spin_outer() -> None:
        deadline = time.thread_time_ns() + 300_000_000
        while time.thread_time_ns() < deadline:
            pass

    def start_inner() -> int:
        # Left active in a Context that is dropped when run() returns.
        return tracer.trace("inner").span_id

    p = profiler.Profiler(tracer=tracer)
    p.start()
    with tracer.trace("outer") as outer:
        contextvars.Context().run(start_inner)
        spin_outer()
    p.stop()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    wall_samples = pprof_utils.get_samples_with_value_type(profile, "wall-time")
    samples = pprof_utils.get_samples_with_function(profile, wall_samples, "spin_outer")
    assert samples
    outer_span_id = pprof_utils.reinterpret_int_as_int64(outer.span_id)
    assert {pprof_utils.get_num_label(profile, sample, "span id") for sample in samples} == {outer_span_id}


@pytest.mark.skipif(not os.getenv("DD_PROFILE_TEST_GEVENT"), reason="requires the profiling gevent test environment")
@pytest.mark.subprocess(
    ddtrace_run=True,
    env={
        "DD_PROFILING_OUTPUT_PPROF": "/tmp/test_stack_suspended_greenlets_keep_their_own_span",
        "_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0",
    },
    err=None,
)
def test_stack_suspended_greenlets_keep_their_own_span() -> None:
    """Label a suspended greenlet's samples with its own span, not the running greenlet's."""
    from gevent import monkey

    monkey.patch_all()

    import os
    import time

    import gevent

    from ddtrace.profiling import profiler
    from ddtrace.trace import tracer
    from tests.profiling.collector import pprof_utils

    def spin() -> None:
        deadline = time.thread_time_ns() + 2_000_000
        while time.thread_time_ns() < deadline:
            pass

    def wait_a() -> None:
        gevent.sleep(0.02)

    def wait_b() -> None:
        gevent.sleep(0.02)

    def worker(name: str, wait) -> int:
        with tracer.trace(name) as span:
            for _ in range(100):
                spin()
                wait()
        return span.span_id

    p = profiler.Profiler(tracer=tracer)
    p.start()
    greenlet_a = gevent.spawn(worker, "a", wait_a)
    greenlet_b = gevent.spawn(worker, "b", wait_b)
    span_a, span_b = greenlet_a.get(timeout=10), greenlet_b.get(timeout=10)
    p.stop()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    wall_samples = pprof_utils.get_samples_with_value_type(profile, "wall-time")
    for wait, own, other in ((wait_a, span_a, span_b), (wait_b, span_b, span_a)):
        samples = pprof_utils.get_samples_with_function(profile, wall_samples, wait.__name__)
        assert samples, wait.__name__
        span_ids = {pprof_utils.get_num_label(profile, sample, "span id") for sample in samples}
        assert pprof_utils.reinterpret_int_as_int64(own) in span_ids, (wait.__name__, span_ids)
        assert pprof_utils.reinterpret_int_as_int64(other) not in span_ids, (wait.__name__, span_ids)


@pytest.mark.subprocess(
    env={
        "DD_PROFILING_OUTPUT_PPROF": "/tmp/test_stack_loop_callback_takes_its_context_span",
        "_DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED": "0",
    },
    err=None,
)
def test_stack_loop_callback_takes_its_context_span() -> None:
    """Label a loop callback's thread samples with the span active in the callback's Context."""
    import asyncio
    import contextvars
    import os
    import time

    from ddtrace.profiling import profiler
    from ddtrace.trace import tracer
    from tests.profiling.collector import pprof_utils

    def spin_callback() -> None:
        deadline = time.thread_time_ns() + 300_000_000
        while time.thread_time_ns() < deadline:
            pass

    async def main() -> int:
        loop = asyncio.get_running_loop()
        done = loop.create_future()
        context = contextvars.Context()
        span = context.run(tracer.trace, "callback")

        def callback() -> None:
            spin_callback()
            done.set_result(None)

        loop.call_soon(callback, context=context)
        await done
        span.finish()
        return span.span_id

    p = profiler.Profiler(tracer=tracer)
    p.start()
    span_id = asyncio.run(main())
    p.stop()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    wall_samples = pprof_utils.get_samples_with_value_type(profile, "wall-time")
    samples = pprof_utils.get_samples_with_function(profile, wall_samples, "spin_callback")
    assert samples
    for sample in samples:
        assert pprof_utils.get_str_label(profile, sample, "task name") is None
        assert pprof_utils.get_num_label(profile, sample, "span id") == pprof_utils.reinterpret_int_as_int64(span_id)

"""The /ready pause under concurrency, failure and forks, and a writer retired while paused."""

import pytest


MICROVM_ENV = {"AWS_LAMBDA_MICROVM_IMAGE_ARN": "arn:aws:lambda:us-east-1::runtime:python3.12"}


@pytest.mark.subprocess(env=MICROVM_ENV)
def test_a_concurrent_ready_waits_for_the_first_to_finish_pausing():
    import threading
    import time

    from ddtrace.internal import threads
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle

    started, stopped = threading.Event(), threading.Event()
    original = threads._before_fork

    def slow_stop():
        started.set()
        time.sleep(0.5)
        original()
        stopped.set()

    threads._before_fork = slow_stop
    first = threading.Thread(
        target=lifecycle.maybe_pause_for_snapshot, args=(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
    )
    first.start()
    assert started.wait(5)
    assert lifecycle.sends_paused(), "the gate closes first, while the threads are still being stopped"

    # The platform snapshots as soon as any /ready returns, so this one must not return early.
    lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
    assert stopped.is_set(), "a second /ready returned while the first was still stopping the threads"
    first.join(5)


@pytest.mark.subprocess(env=MICROVM_ENV)
def test_a_failed_pause_does_not_fail_ready_and_the_next_ready_pauses_again():
    import time

    from ddtrace.internal import periodic
    from ddtrace.internal import threads
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle

    ticks = []

    class Ticker(periodic.PeriodicService):
        def periodic(self):
            ticks.append(time.monotonic())

    ticker = Ticker(0.01)
    ticker.start()
    deadline = time.monotonic() + 5
    while not ticks and time.monotonic() < deadline:
        time.sleep(0.01)
    assert ticks

    calls = []
    original = threads._before_fork

    def fail_once():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("stopping the threads failed")
        original()

    threads._before_fork = fail_once

    # The failure is logged, not raised: a /ready that fails would fail the readiness request.
    lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
    assert lifecycle.sends_paused()
    before = len(ticks)
    time.sleep(0.1)
    assert len(ticks) > before, "the failed pause left the threads running"

    lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
    assert len(calls) == 2, "the next /ready runs the pause again"
    paused = len(ticks)
    time.sleep(0.2)
    assert len(ticks) == paused, "the retried pause stops the threads"

    # A completed pause is not run again.
    lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
    assert len(calls) == 2
    ticker.stop()


@pytest.mark.subprocess(env=MICROVM_ENV)
def test_a_native_panic_in_the_pause_does_not_fail_ready():
    from ddtrace.internal.native_runtime import NativeRuntime
    from ddtrace.internal.native_runtime import get_native_runtime
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle

    # The runtime must exist, or the pause does not call into it.
    get_native_runtime()
    # The shape pyo3 gives a Rust panic: not an Exception.
    panic = type("PanicException", (BaseException,), {"__module__": "pyo3_runtime"})

    def panics(self):
        raise panic("native pause panicked")

    NativeRuntime.before_fork = panics

    lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
    assert lifecycle.sends_paused(), "the gate stays closed, and /run resumes the runtime"


@pytest.mark.subprocess(env=MICROVM_ENV)
def test_the_gate_is_tied_to_the_process_that_paused():
    import os

    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle

    lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
    assert lifecycle.sends_paused()

    # A process with another ID inherited the state without ever being told to pause.
    lifecycle._paused_pid = os.getpid() + 1
    assert not lifecycle.sends_paused()


@pytest.mark.subprocess(env=MICROVM_ENV)
def test_a_child_of_a_native_only_fork_is_not_paused_and_its_parent_is():
    import ctypes
    import os

    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle

    lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)
    assert lifecycle.sends_paused()

    reader, writer = os.pipe()
    # fork() through libc runs no Python at-fork hook, as in a C extension, so nothing resets the child's state.
    pid = ctypes.CDLL(None).fork()
    if pid == 0:
        try:
            os.write(writer, b"paused" if lifecycle.sends_paused() else b"sending")
        finally:
            os._exit(0)
    os.close(writer)
    with os.fdopen(reader, "rb") as pipe:
        report = pipe.read()
    os.waitpid(pid, 0)
    assert report == b"sending", "the child kept the paused gate: nothing would ever send from it"
    assert lifecycle.sends_paused(), "the parent stays paused"


@pytest.mark.subprocess(env=MICROVM_ENV)
def test_a_writer_retired_while_paused_stays_listed_until_the_refresh():
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_METHOD
    from ddtrace.internal.serverless import MICROVM_READY_HOOK_PATH
    from ddtrace.internal.serverless import _microvm_lifecycle as lifecycle
    from ddtrace.trace import tracer

    with tracer.trace("pre_ready"):
        pass
    lifecycle.maybe_pause_for_snapshot(MICROVM_READY_HOOK_METHOD, MICROVM_READY_HOOK_PATH)

    tracer.configure(trace_processors=[])

    aggregator = tracer._span_aggregator
    # Finishing it now would send nothing and then forget the writer with its buffered spans.
    assert len(aggregator._retired_writers) == 1

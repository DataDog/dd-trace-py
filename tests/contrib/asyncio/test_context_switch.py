import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context
from contextvars import ContextVar
from contextvars import copy_context
import os
import signal
import socket
import sys
import threading
from types import FunctionType
from types import SimpleNamespace
from typing import Any
from typing import Optional

import pytest

from ddtrace.contrib.internal.asyncio import _context_switch
from ddtrace.contrib.internal.asyncio import _context_switch_uvloop
from ddtrace.contrib.internal.asyncio.patch import _wrapped_create_task as _wrapped_trace_create_task
from ddtrace.contrib.internal.asyncio.patch import patch
from ddtrace.contrib.internal.asyncio.patch import unpatch
from ddtrace.internal import core
from ddtrace.internal._context_watcher import PYTHON_CONTEXT_SWITCH_EVENT
from ddtrace.internal._context_watcher import PYTHON_CONTEXT_SWITCH_LISTENERS_CHANGED
from ddtrace.internal.opentelemetry.thread_context import register_otel_thread_context_listener
from ddtrace.internal.opentelemetry.thread_context import unregister_otel_thread_context_listener
from ddtrace.internal.wrapping import is_wrapped
from ddtrace.internal.wrapping import is_wrapped_with


def _new_uvloop_event_loop():
    uvloop = pytest.importorskip("uvloop")

    return uvloop.new_event_loop()


@pytest.fixture
def asyncio_patch_state():
    was_patched = getattr(asyncio, "_datadog_patch", False)
    unpatch()
    try:
        yield
    finally:
        unpatch()
        if was_patched:
            patch()


@pytest.fixture
def context_switches(tracer, asyncio_patch_state):
    switches = []

    def record_context_switch():
        switches.append(tracer.context_provider.active())

    core.on(PYTHON_CONTEXT_SWITCH_EVENT, record_context_switch)
    try:
        patch()
        if not _context_switch.context_switches_require_fallback():
            pytest.skip("the native context watcher is active")
        yield switches
    finally:
        core.reset_listeners(PYTHON_CONTEXT_SWITCH_EVENT, record_context_switch)


@pytest.fixture
def uvloop_dispatches(asyncio_patch_state, monkeypatch):
    """Record only calls to core.dispatch made by the uvloop wrapper."""
    marker = ContextVar("uvloop_context_switch_marker", default=None)
    dispatched_contexts = []

    def record_context_switch(_event):
        dispatched_contexts.append(marker.get())

    monkeypatch.setattr(_context_switch, "context_switches_require_fallback", lambda: True)
    monkeypatch.setattr(_context_switch_uvloop, "core", SimpleNamespace(dispatch=record_context_switch))
    patch()
    return marker, dispatched_contexts


@pytest.mark.parametrize("fallback_required", [False, True])
def test_context_switch_hooks_follow_runtime_capability(fallback_required, asyncio_patch_state, monkeypatch):
    """Install fallback hooks only when needed, avoiding overlap with the native watcher."""
    monkeypatch.setattr(_context_switch, "context_switches_require_fallback", lambda: fallback_required)
    eager_task_factory = getattr(asyncio, "eager_task_factory", None)

    patch()

    eager_fallback = fallback_required and _context_switch._eager_task_factory_code is not None
    exception_handler_fallback = fallback_required and sys.version_info < (3, 12)
    assert is_wrapped_with(asyncio.BaseEventLoop.create_task, _wrapped_trace_create_task)
    assert is_wrapped_with(asyncio.BaseEventLoop.create_task, _context_switch._wrapped_create_task) is eager_fallback
    assert is_wrapped_with(asyncio.Handle._run, _context_switch._wrapped_run_handle) is fallback_required
    assert (
        is_wrapped_with(asyncio.BaseEventLoop.call_exception_handler, _context_switch._wrapped_call_exception_handler)
        is exception_handler_fallback
    )
    if eager_task_factory is not None:
        assert asyncio.eager_task_factory is eager_task_factory
        assert (
            is_wrapped_with(asyncio.eager_task_factory, _context_switch._wrapped_eager_task_factory) is eager_fallback
        )
    assert not is_wrapped(asyncio.to_thread)

    unpatch()
    assert not is_wrapped(asyncio.BaseEventLoop.create_task)
    assert not is_wrapped(asyncio.Handle._run)
    assert not is_wrapped(asyncio.BaseEventLoop.call_exception_handler)
    if eager_task_factory is not None:
        assert asyncio.eager_task_factory is eager_task_factory
        assert not is_wrapped(asyncio.eager_task_factory)


@pytest.mark.subprocess(
    env={"DD_TRACE_OTEL_CTX_ENABLED": "false"},
    parametrize={
        "TASK_MODE": [
            "lazy",
            pytest.param(
                "eager_factory",
                marks=pytest.mark.skipif(sys.version_info < (3, 12), reason="eager tasks require Python 3.12+"),
            ),
            pytest.param(
                "direct_eager_factory",
                marks=pytest.mark.skipif(sys.version_info < (3, 12), reason="eager tasks require Python 3.12+"),
            ),
            pytest.param(
                "eager_start",
                marks=pytest.mark.skipif(
                    sys.version_info < (3, 14), reason="loop.create_task(eager_start=...) requires Python 3.14+"
                ),
            ),
        ]
    },
)
def test_task_creation_publishes_only_inline_context_switches():
    """Leave lazy tasks untouched and publish one switch pair for eager task construction."""
    import asyncio
    from contextvars import ContextVar
    from contextvars import copy_context
    import os

    from ddtrace.contrib.internal.asyncio.patch import patch
    from ddtrace.contrib.internal.asyncio.patch import unpatch
    from ddtrace.internal import core
    from ddtrace.internal._context_watcher import PYTHON_CONTEXT_SWITCH_EVENT

    mode = os.environ["TASK_MODE"]
    eager_task_factory = getattr(asyncio, "eager_task_factory", None)
    marker = ContextVar("marker", default=None)
    switches = []

    def record_context_switch():
        switches.append(marker.get())

    async def child():
        return "done"

    async def main():
        loop = asyncio.get_running_loop()
        original_factory = loop.get_task_factory()
        marker.set("task")
        task_context = copy_context()
        marker.set("caller")

        try:
            switches.clear()
            if mode == "lazy":
                task = loop.create_task(child())
            elif mode == "eager_factory":
                assert eager_task_factory is not None
                loop.set_task_factory(eager_task_factory)
                task = loop.create_task(child(), context=task_context)
            elif mode == "direct_eager_factory":
                assert eager_task_factory is not None
                task = eager_task_factory(loop, child(), context=task_context)
            else:
                task = loop.create_task(child(), context=task_context, eager_start=True)

            assert switches == ([] if mode == "lazy" else ["task", "caller"])
            assert await task == "done"
        finally:
            loop.set_task_factory(original_factory)

    core.on(PYTHON_CONTEXT_SWITCH_EVENT, record_context_switch)
    unpatch()
    patch()

    try:
        asyncio.run(main())
    finally:
        unpatch()
        core.reset_listeners(PYTHON_CONTEXT_SWITCH_EVENT, record_context_switch)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.version_info < (3, 12), reason="eager tasks require Python 3.12+")
async def test_eager_task_factory_rejects_non_coroutines_synchronously(asyncio_patch_state, monkeypatch):
    """Preserve asyncio's synchronous input validation while the eager fallback is active."""
    monkeypatch.setattr(_context_switch, "context_switches_require_fallback", lambda: True)
    patch()

    loop = asyncio.get_running_loop()
    original_factory = loop.get_task_factory()
    loop.set_task_factory(asyncio.eager_task_factory)
    try:
        with pytest.raises(TypeError):
            loop.create_task(1)
    finally:
        loop.set_task_factory(original_factory)


def test_callback_failure_reports_the_application_callback(context_switches):
    """Keep asyncio error reports attributed to the application despite the temporary callback wrapper."""

    def application_callback():
        raise RuntimeError("application failure")

    loop = asyncio.new_event_loop()
    handled = []
    loop.set_exception_handler(lambda _loop, context: handled.append(context))
    try:
        handle = asyncio.Handle(application_callback, (), loop, context=copy_context())
        handle._run()
    finally:
        loop.close()

    assert len(handled) == 1
    assert handled[0]["exception"].args == ("application failure",)
    assert "application_callback" in handled[0]["message"]
    assert handle._callback is application_callback


@pytest.mark.skipif(sys.version_info >= (3, 12), reason="exception handlers inherit the originating context on 3.12+")
def test_callback_failure_resynchronizes_before_exception_handler(context_switches):
    """Publish the ambient context before a pre-3.12 exception handler runs."""
    marker = ContextVar("marker", default="ambient")
    published = []
    handled = []

    def record_context_switch():
        published.append(marker.get())

    def application_callback():
        raise RuntimeError("application failure")

    token = marker.set("callback")
    callback_context = copy_context()
    marker.reset(token)

    loop = asyncio.new_event_loop()
    loop.set_exception_handler(lambda _loop, _context: handled.append((marker.get(), published[-1])))
    core.on(PYTHON_CONTEXT_SWITCH_EVENT, record_context_switch)
    try:
        asyncio.Handle(application_callback, (), loop, context=callback_context)._run()
    finally:
        core.reset_listeners(PYTHON_CONTEXT_SWITCH_EVENT, record_context_switch)
        loop.close()

    assert handled == [("ambient", "ambient")]


def _run_uvloop(loop, timeout=5):
    """Run until a callback stops the loop, failing after a timeout instead of hanging CI."""
    overran = []

    def give_up():
        overran.append(True)
        loop.call_soon_threadsafe(loop.stop)

    # A thread rather than loop.call_later: scheduling from here would add a publication
    # to the ones these tests count, and would do it after the ambient marker is set.
    watchdog = threading.Timer(timeout, give_up)
    watchdog.start()
    try:
        loop.run_forever()
    finally:
        watchdog.cancel()

    assert not overran, "the loop was still running after %s seconds" % timeout


def _schedule(loop, entry_point, callback, context):
    """Queue a callback through one of uvloop's Python scheduling entry points."""
    if entry_point == "call_soon_threadsafe":
        # It has its own wrapper and runs on its own thread, so it is scheduled separately.
        scheduler = threading.Thread(target=loop.call_soon_threadsafe, args=(callback,), kwargs={"context": context})
        scheduler.start()
        scheduler.join()
    elif entry_point == "call_later":
        loop.call_later(0, callback, context=context)
    elif entry_point == "call_at":
        loop.call_at(loop.time(), callback, context=context)
    else:
        loop.call_soon(callback, context=context)


# Every Loop method the shim covers, listed here so that dropping one from _patch shows
# up as a coverage gap rather than as one less method to check.
_UVLOOP_CALLBACK_METHODS: tuple[str, ...] = (
    "call_soon",
    "call_soon_threadsafe",
    "call_later",
    "add_reader",
    "add_writer",
    "add_signal_handler",
)
_UVLOOP_METHODS: tuple[str, ...] = (*_UVLOOP_CALLBACK_METHODS, "call_exception_handler", "run_forever")


def _wrapper_state(uvloop):
    """Which Loop methods currently carry this module's own wrapper."""
    state: dict[str, bool] = {}
    for method in _UVLOOP_METHODS:
        current: Any = getattr(uvloop.Loop, method)
        wrapper: Any = getattr(current, "_self_wrapper", current)
        state[method] = getattr(wrapper, "__globals__", None) is vars(_context_switch_uvloop)
    return state


# call_at is only covered because uvloop implements it by calling call_later. Keeping it
# here catches both a publication lost if that stops being true and a duplicate one if
# call_at is ever wrapped too.
@pytest.mark.parametrize("entry_point", ["call_soon", "call_soon_threadsafe", "call_later", "call_at"])
def test_uvloop_callbacks_publish_the_captured_context(uvloop_dispatches, entry_point):
    """Every scheduling entry point enters the callback context and restores the ambient one."""
    marker, dispatched_contexts = uvloop_dispatches
    loop = _new_uvloop_event_loop()
    try:
        marker.set("callback")
        callback_context = copy_context()
        # The ambient marker is set after scheduling on purpose: only a snapshot taken as
        # run_forever is entered can see it. One taken at schedule or patch time would
        # report "callback" here instead.
        _schedule(loop, entry_point, loop.stop, callback_context)
        marker.set("ambient")
        _run_uvloop(loop)

        assert dispatched_contexts == ["callback", "ambient", "ambient"]
    finally:
        loop.close()


@pytest.mark.parametrize("method", ["add_reader", "add_writer", "add_signal_handler"])
def test_uvloop_registered_callbacks_publish_the_captured_context(uvloop_dispatches, method):
    """These callbacks keep the Context of their registration, not of the run that dispatches them."""
    marker, dispatched_contexts = uvloop_dispatches
    loop = _new_uvloop_event_loop()
    reader, writer = socket.socketpair()
    source: int = {
        "add_reader": reader.fileno(),
        "add_writer": writer.fileno(),
        "add_signal_handler": signal.SIGUSR1,
    }[method]
    try:
        marker.set("callback")
        copy_context().run(getattr(loop, method), source, loop.stop)
        marker.set("ambient")
        if method == "add_reader":
            writer.send(b"!")
        elif method == "add_signal_handler":
            loop.call_soon(os.kill, os.getpid(), source)
        _run_uvloop(loop)

        # Delivering the signal takes a callback of its own, scheduled from the ambient context.
        delivery: list[str] = ["ambient", "ambient"] if method == "add_signal_handler" else []
        first: int = len(delivery)
        assert dispatched_contexts[:first] == delivery
        assert dispatched_contexts[first : first + 2] == ["callback", "ambient"]
        assert dispatched_contexts[-1] == "ambient"
    finally:
        getattr(loop, method.replace("add_", "remove_"))(source)
        loop.close()
        reader.close()
        writer.close()


@pytest.mark.parametrize("method", _UVLOOP_CALLBACK_METHODS)
def test_uvloop_scheduling_does_not_allocate_a_bound_wrapper(uvloop_dispatches, method):
    """Scheduling runs once per callback, so its hook must bind as cheaply as any other method.

    A wrapt wrapper would create a proxy object on each attribute access.
    """
    uvloop = pytest.importorskip("uvloop")

    assert _wrapper_state(uvloop)[method]
    assert type(vars(uvloop.Loop)[method]) is FunctionType


def test_uvloop_scheduling_forwards_arguments(uvloop_dispatches):
    """The callback is found by position or keyword, and everything else reaches uvloop as given."""
    marker, dispatched_contexts = uvloop_dispatches
    loop = _new_uvloop_event_loop()
    calls: list[tuple[object, ...]] = []

    def record(*args: object) -> None:
        calls.append(args)

    try:
        marker.set("callback")
        loop.call_soon(record, 1, 2)
        loop.call_soon(callback=record)
        loop.call_later(0, record, 3)
        loop.call_later(delay=0, callback=record)
        loop.call_later(0.01, loop.stop)
        marker.set("ambient")
        _run_uvloop(loop)

        assert calls == [(1, 2), (), (3,), ()]
        assert dispatched_contexts == ["callback", "ambient"] * 5 + ["ambient"]

        # uvloop does its own validation, so its errors must not turn into ours.
        with pytest.raises(TypeError):
            loop.call_soon()
        with pytest.raises(TypeError):
            loop.call_soon(record, callback=record)
        with pytest.raises(TypeError):
            loop.call_soon(record, unknown=1)
    finally:
        loop.close()


def test_uvloop_listener_writes_do_not_reach_the_ambient_snapshot(asyncio_patch_state, monkeypatch):
    """Each exit is published from the same ambient Context, whatever listeners wrote last time."""
    writes: ContextVar[int] = ContextVar("listener_writes", default=0)
    seen: list[int] = []

    def write_context(_event: str) -> None:
        seen.append(writes.get())
        writes.set(writes.get() + 1)

    monkeypatch.setattr(_context_switch, "context_switches_require_fallback", lambda: True)
    monkeypatch.setattr(_context_switch_uvloop, "core", SimpleNamespace(dispatch=write_context))
    patch()
    loop = _new_uvloop_event_loop()
    try:
        for _ in range(3):
            loop.call_soon(lambda: None, context=copy_context())
        loop.call_soon(loop.stop, context=copy_context())
        _run_uvloop(loop)

        assert seen == [0] * 9
    finally:
        loop.close()


def _published_after(loop, callback, context):
    """Run callback on the loop, then read the native record the way an external reader would.

    The probe is scheduled through the unwrapped method, so nothing is published between the
    callback's exit and the read.
    """
    from tests.tracer.test_otel_thread_context import _published_context

    published: list[Optional[tuple[int, int, int, int]]] = []
    unwrapped_call_soon: Any = type(loop).call_soon.__wrapped__
    loop.call_soon(callback, context=context)
    unwrapped_call_soon(loop, lambda: published.append(_published_context()))
    loop.call_soon(loop.stop)
    _run_uvloop(loop)
    assert len(published) == 1
    return published[0]


@pytest.fixture
def otel_thread_context_listener(tracer, asyncio_patch_state):
    if sys.platform != "linux":
        pytest.skip("OTel thread context is only published on Linux")
    listeners = register_otel_thread_context_listener(tracer)
    assert listeners is not None
    try:
        patch()
        if not _context_switch.context_switches_require_fallback():
            pytest.skip("the native context watcher is active")
        yield
    finally:
        unregister_otel_thread_context_listener(listeners)


@pytest.mark.parametrize("scenario", ["other_span", "raises", "activates_in_callback", "same_span_new_priority"])
def test_uvloop_native_thread_context_is_current_after_each_callback(tracer, otel_thread_context_listener, scenario):
    """An external reader never sees a finished callback's span, nor a stale record for the ambient one."""
    loop = _new_uvloop_event_loop()
    loop.set_exception_handler(lambda _loop, _context: None)
    other: Any = tracer.start_span("other", activate=False)
    try:
        with tracer.trace("ambient") as ambient:
            ambient.context.sampling_priority = 1
            context: Context = copy_context()

            def callback() -> None:
                if scenario == "activates_in_callback":
                    # Writes the native record directly, without a context switch.
                    tracer.context_provider.activate(other)
                elif scenario == "same_span_new_priority":
                    # Same active span on both sides of the exit, but a different record.
                    ambient.context.sampling_priority = 0
                elif scenario == "raises":
                    raise RuntimeError("application failure")

            if scenario in ("other_span", "raises"):
                context.run(tracer.context_provider.activate, other)

            published: Any = _published_after(loop, callback, context)
            flags: int = 0 if scenario == "same_span_new_priority" else 1
            assert published == (ambient.trace_id, ambient.span_id, flags, ambient.span_id)
    finally:
        other.finish()
        loop.close()


def test_uvloop_native_thread_context_is_per_loop_thread(tracer, otel_thread_context_listener):
    """Loops running at the same time on different threads each restore their own ambient span."""
    both_in_callback: threading.Barrier = threading.Barrier(2, timeout=5)

    def run_loop(name: str) -> bool:
        loop = _new_uvloop_event_loop()
        try:
            with tracer.trace(name) as ambient:
                context: Context = copy_context()
                context.run(tracer.context_provider.activate, None)
                published: Any = _published_after(loop, both_in_callback.wait, context)
                return bool(published[:2] == (ambient.trace_id, ambient.span_id))
        finally:
            loop.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert list(executor.map(run_loop, ("one", "two"))) == [True, True]


def test_uvloop_callback_failure_reports_the_callback_context(uvloop_dispatches):
    """uvloop runs the exception handler in the failed callback's context, not the ambient one."""
    marker, dispatched_contexts = uvloop_dispatches
    loop = _new_uvloop_event_loop()
    handled = []

    def application_callback():
        raise RuntimeError("application failure")

    def exception_handler(_loop, _context):
        handled.append((marker.get(), dispatched_contexts[-1]))
        loop.stop()

    try:
        loop.set_exception_handler(exception_handler)
        marker.set("callback")
        callback_context = copy_context()
        loop.call_soon(application_callback, context=callback_context)
        marker.set("ambient")
        _run_uvloop(loop)

        # The handler runs in the failed callback's context, and that is what was published.
        assert handled == [("callback", "callback")]
        # The failed callback publishes its exit too, before uvloop calls the handler.
        assert dispatched_contexts == ["callback", "ambient", "callback", "ambient", "ambient"]
    finally:
        loop.close()


def test_uvloop_uninstall_in_callback_still_restores_the_ambient_context(uvloop_dispatches):
    """Uninstalling during a callback must not leave an entry publication without its exit."""
    marker, dispatched_contexts = uvloop_dispatches
    loop = _new_uvloop_event_loop()
    observed = []
    try:
        marker.set("callback")
        callback_context = copy_context()

        def callback():
            observed.append(list(dispatched_contexts))
            unpatch()
            loop.stop()

        loop.call_soon(callback, context=callback_context)
        marker.set("ambient")
        _run_uvloop(loop)

        assert observed == [["callback"]]
        assert dispatched_contexts == ["callback", "ambient", "ambient"]
    finally:
        loop.close()


def test_uvloop_rejected_nested_run_publishes_nothing(uvloop_dispatches):
    """A refused re-entry publishes no switch and leaves the outer run's snapshot intact."""
    marker, dispatched_contexts = uvloop_dispatches
    loop = _new_uvloop_event_loop()
    rejected = []

    def nested_run():
        with pytest.raises(RuntimeError):
            loop.run_forever()
        rejected.append(True)

    try:
        marker.set("callback")
        callback_context = copy_context()
        loop.call_soon(nested_run, context=callback_context)
        loop.call_soon(loop.stop, context=callback_context)
        marker.set("ambient")
        _run_uvloop(loop)

        assert rejected == [True]
        assert dispatched_contexts == ["callback", "ambient", "callback", "ambient", "ambient"]
    finally:
        loop.close()


def test_uvloop_late_patch_skips_the_run_in_progress(asyncio_patch_state, monkeypatch):
    """Do not emit half a switch for a running loop; start at its next complete run."""
    marker = ContextVar("late_patch_marker", default=None)
    dispatched_contexts = []

    def record_context_switch(_event):
        dispatched_contexts.append(marker.get())

    async def main(loop):
        # This run started before patching, so it has no Context to restore to.
        marker.set("ambient")
        monkeypatch.setattr(_context_switch, "context_switches_require_fallback", lambda: True)
        monkeypatch.setattr(_context_switch_uvloop, "core", SimpleNamespace(dispatch=record_context_switch))
        patch()

        marker.set("callback")
        callback_context = copy_context()
        done = loop.create_future()
        loop.call_soon(done.set_result, None, context=callback_context)
        marker.set("ambient")
        await done

    loop = _new_uvloop_event_loop()
    try:
        # wait_for, not a bare run: this exercises the pass-through branch, where a
        # regression queues nothing at all and the loop would otherwise never return.
        loop.run_until_complete(asyncio.wait_for(main(loop), 5))
        assert dispatched_contexts == []

        marker.set("next_callback")
        callback_context = copy_context()
        loop.call_soon(loop.stop, context=callback_context)
        marker.set("next_ambient")
        _run_uvloop(loop)

        assert dispatched_contexts == ["next_callback", "next_ambient", "next_ambient"]
    finally:
        loop.close()


@pytest.mark.parametrize("fallback_required", [False, True])
def test_uvloop_scheduling_hooks_follow_install_state(asyncio_patch_state, monkeypatch, fallback_required):
    """Install uvloop wrappers only for fallback runtimes and remove them without residue."""
    uvloop = pytest.importorskip("uvloop")
    monkeypatch.setattr(_context_switch, "context_switches_require_fallback", lambda: fallback_required)
    unwrapped: dict[str, bool] = {method: False for method in _UVLOOP_METHODS}
    installed: dict[str, bool] = {method: fallback_required for method in _UVLOOP_METHODS}

    assert _wrapper_state(uvloop) == unwrapped

    patch()
    assert _wrapper_state(uvloop) == installed

    unpatch()
    assert _wrapper_state(uvloop) == unwrapped

    patch()
    assert _wrapper_state(uvloop) == installed


@pytest.mark.parametrize("loop_factory", [asyncio.new_event_loop, _new_uvloop_event_loop], ids=["asyncio", "uvloop"])
def test_task_switches_publish_the_resumed_context(tracer, context_switches, loop_factory):
    """Both loop implementations expose each resumed child span before returning to ambient."""

    async def child(name):
        with tracer.trace(name) as span:
            await asyncio.sleep(0)
            assert context_switches[-1] is span

    async def main():
        await asyncio.gather(child("first"), child("second"))

    loop = loop_factory()
    try:
        with tracer.trace("ambient") as ambient:
            loop.run_until_complete(main())
            assert context_switches[-1] is ambient
    finally:
        loop.close()


def test_install_retries_when_context_switch_listeners_appear(asyncio_patch_state):
    """The OTel thread context product can register its listeners after this integration
    was patched (uWSGI masters patch before the products start in the workers); the
    registration must retry the fallback install that patch time skipped.
    """
    patch()
    assert asyncio._datadog_patch is True
    assert _context_switch._installed is False

    def _listener():
        pass

    core.on(PYTHON_CONTEXT_SWITCH_EVENT, _listener)
    try:
        core.dispatch(PYTHON_CONTEXT_SWITCH_LISTENERS_CHANGED)
        if _context_switch.context_switches_require_fallback():
            assert _context_switch._installed is True
        else:
            assert _context_switch._installed is False
    finally:
        core.reset_listeners(PYTHON_CONTEXT_SWITCH_EVENT, _listener)
    unpatch()
    assert asyncio._datadog_patch is False


def test_listener_registration_does_not_install_after_unpatch(asyncio_patch_state):
    """The retry serves the patch the integration was asked for, not a request of its own."""
    patch()
    unpatch()
    assert asyncio._datadog_patch is False

    def _listener():
        pass

    core.on(PYTHON_CONTEXT_SWITCH_EVENT, _listener)
    try:
        core.dispatch(PYTHON_CONTEXT_SWITCH_LISTENERS_CHANGED)
        assert _context_switch._installed is False
        assert asyncio._datadog_patch is False
    finally:
        core.reset_listeners(PYTHON_CONTEXT_SWITCH_EVENT, _listener)

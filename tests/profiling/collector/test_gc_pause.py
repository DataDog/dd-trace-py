"""Tests for the native GC pause tracker extension, _gc_pause.

The Python-free core has its own GoogleTest cases in
ddtrace/internal/datadog/profiling/stack/test/test_gc_pause_core.cpp: the event cap and its
reserved slots, lock contention, a fork while another thread holds the lock, and a race
between the callback and drain().
"""

from __future__ import annotations

import _thread
import functools
import gc
import os
import sys
import threading
import time
from types import ModuleType
from typing import Any
from typing import Callable
from typing import Iterator
from typing import Optional
from unittest import mock

import pytest

from ddtrace.internal.datadog.profiling import gc_pause
from ddtrace.internal.datadog.profiling.gc_pause import _gc_pause
from tests.profiling.collector.stack.gc_utils import busy_cyclic_collection
from tests.profiling.collector.stack.gc_utils import ddtrace_gc_callbacks


CALLBACK_NAME: str = "_ddtrace_gc_pause_callback"

# Python 3.11.9 is not compatible with gevent, as in test_stack.py.
GEVENT_COMPATIBLE_WITH_PYTHON_VERSION: bool = bool(os.getenv("DD_PROFILE_TEST_GEVENT", False)) and (
    sys.version_info < (3, 11, 9) or sys.version_info >= (3, 12, 5)
)


def _testcapi_has(name: str) -> bool:
    try:
        import _testcapi
    except ImportError:
        return False
    return hasattr(_testcapi, name)


def _pause_callbacks() -> list[Any]:
    return [callback for callback in gc.callbacks if getattr(callback, "__name__", None) == CALLBACK_NAME]


def _pause_callback() -> Callable[..., Any]:
    callbacks: list[Any] = _pause_callbacks()
    assert len(callbacks) == 1
    callback: Callable[..., Any] = callbacks[0]
    return callback


def _empty(window: Optional[_gc_pause.Window]) -> bool:
    return (
        window is not None
        and window.pause_count == (0, 0, 0)
        and window.pause_total_ns == (0, 0, 0)
        and window.events == ()
        and window.dropped_pauses == 0
        and window.skipped == 0
    )


def _reset_tracker() -> None:
    _gc_pause.stop()
    # A failed start() or stop() leaves the callback registered but inert, and stop() skips an
    # uninstalled tracker, so remove it here or it leaks into whichever test runs next.
    for callback in _pause_callbacks():
        gc.callbacks.remove(callback)
    _gc_pause.drain()


@pytest.fixture
def tracker() -> Iterator[ModuleType]:
    """The extension, stopped and empty, with automatic collections off so counts are exact."""
    gc_was_enabled: bool = gc.isenabled()
    gc.disable()
    _reset_tracker()
    try:
        yield _gc_pause
    finally:
        _reset_tracker()
        if gc_was_enabled:
            gc.enable()


def test_module_is_available() -> None:
    assert gc_pause.is_available, gc_pause.failure_msg
    assert gc_pause.start is _gc_pause.start


def test_start_installs_once_and_stop_removes(tracker: ModuleType) -> None:
    assert _pause_callbacks() == []

    tracker.start(None)
    callback: Callable[..., Any] = _pause_callback()
    tracker.start(None)
    assert _pause_callbacks() == [callback]
    assert tracker._state()["installed"] == 1
    # The stack sampler's GC frame helpers look for a different callback.
    assert callback not in ddtrace_gc_callbacks(gc)

    tracker.stop()
    assert _pause_callbacks() == []
    assert tracker._state()["installed"] == 0
    tracker.stop()

    tracker.start(None)
    assert _pause_callbacks() == [callback]


def test_stop_leaves_other_gc_callbacks(tracker: ModuleType) -> None:
    # remove_all matches by identity under one list critical section, so neighbors stay.
    def app_callback(phase: str, info: dict[str, Any]) -> None:
        return None

    gc.callbacks.append(app_callback)
    try:
        tracker.start(None)
        pause_callback: Callable[..., Any] = _pause_callback()
        assert gc.callbacks.count(app_callback) == 1
        assert pause_callback in gc.callbacks

        tracker.stop()
        assert _pause_callbacks() == []
        assert app_callback in gc.callbacks
        assert pause_callback not in gc.callbacks
    finally:
        while app_callback in gc.callbacks:
            gc.callbacks.remove(app_callback)


def test_concurrent_start_installs_the_callback_once(tracker: ModuleType) -> None:
    # Free-threaded 3.13 can race two start() calls through append_once(); the install lock
    # keeps a single callback even when many threads start at once.
    barrier: threading.Barrier = threading.Barrier(8)
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            tracker.start(None)
        except BaseException as exc:
            errors.append(exc)

    threads: list[threading.Thread] = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()

    assert errors == []
    assert _pause_callbacks() == [_pause_callback()]
    assert tracker._state()["installed"] == 1


def test_drain_counts_collections_per_generation(tracker: ModuleType) -> None:
    tracker.start(None)
    for generation in (0, 0, 0, 1, 2):
        gc.collect(generation)

    window: Any = tracker.drain()
    assert type(window) is tracker.Window
    assert window.pause_count == (3, 1, 1)
    assert window[0] == window.pause_count
    assert all(total >= 0 for total in window.pause_total_ns)
    assert window.pause_total_ns[2] > 0
    assert window.events == ()
    assert (window.dropped_pauses, window.dropped_pause_ns, window.skipped) == (0, 0, 0)

    assert _empty(tracker.drain())


def test_state_reports_the_current_window(tracker: ModuleType) -> None:
    tracker.start(1_000_000_000)
    gc.collect(0)
    gc.collect(1)

    state: dict[str, int] = tracker._state()
    assert state["threshold_ns"] == 1_000_000_000
    assert (state["pause_count_0"], state["pause_count_1"], state["pause_count_2"]) == (1, 1, 0)
    assert state["pause_total_ns_2"] == 0
    assert state["starts_in_flight"] == 0
    assert state["drain_busy"] == 0

    window: Any = tracker.drain()
    assert window.pause_total_ns[:2] == (state["pause_total_ns_0"], state["pause_total_ns_1"])


def test_threshold_zero_makes_every_pause_an_event(tracker: ModuleType) -> None:
    tracker.start(0)
    before_ns: int = time.monotonic_ns()
    gc.collect(0)
    gc.collect(2)
    after_ns: int = time.monotonic_ns()

    window: Any = tracker.drain()
    assert [event[0] for event in window.events] == [0, 2]
    for _generation, pause_ns, end_ns, thread_id, native_thread_id in window.events:
        assert pause_ns >= 0
        # The end time uses the clock behind time.monotonic_ns.
        assert before_ns <= end_ns <= after_ns
        assert thread_id == _thread.get_ident()
        assert native_thread_id == _thread.get_native_id()
    # Events are not in the totals.
    assert window.pause_count == (0, 0, 0)
    assert window.pause_total_ns == (0, 0, 0)


def test_none_threshold_keeps_no_events(tracker: ModuleType) -> None:
    tracker.start(None)
    busy_cyclic_collection(0.05)

    window: Any = tracker.drain()
    assert window.events == ()
    assert window.pause_count[2] == 1
    assert window.pause_total_ns[2] > 0
    assert window.dropped_pauses == 0
    assert tracker._state()["threshold_ns"] == -1


def test_long_pause_becomes_event(tracker: ModuleType) -> None:
    tracker.start(1_000_000)
    busy_cyclic_collection(0.05)

    window: Any = tracker.drain()
    assert len(window.events) == 1
    generation: int = window.events[0][0]
    pause_ns: int = window.events[0][1]
    assert generation == 2
    # The pause is the collecting thread's CPU time, spent in the finalizer's busy loop.
    assert pause_ns >= 1_000_000
    assert window.pause_count[2] == 0


def test_event_keeps_native_id_after_thread_exits(tracker: ModuleType) -> None:
    tracker.start(0)
    worker_ids: list[int] = []

    def collect() -> None:
        worker_ids.extend((_thread.get_ident(), _thread.get_native_id()))
        gc.collect(0)

    worker: threading.Thread = threading.Thread(target=collect)
    worker.start()
    worker.join()

    window: Any = tracker.drain()
    assert len(window.events) == 1
    assert list(window.events[0][3:]) == worker_ids


def test_event_thread_id_ignores_later_get_ident_patch(tracker: ModuleType) -> None:
    tracker.start(0)
    thread_id: int = _thread.get_ident()
    with mock.patch("_thread.get_ident", return_value=1), mock.patch("threading.get_ident", return_value=1):
        gc.collect(0)

    window: Any = tracker.drain()
    assert window.events[0][3] == thread_id


def test_stop_keeps_the_window_for_a_last_drain(tracker: ModuleType) -> None:
    tracker.start(None)
    gc.collect(0)
    tracker.stop()
    gc.collect(0)

    window: Any = tracker.drain()
    assert window.pause_count == (1, 0, 0)


def test_start_begins_an_empty_window(tracker: ModuleType) -> None:
    tracker.start(None)
    gc.collect(0)
    _pause_callback()("start", {"generation": 2})
    tracker.start(None)

    assert tracker._state()["starts_in_flight"] == 0
    assert _empty(tracker.drain())


def test_bad_threshold_raises_and_changes_nothing(tracker: ModuleType) -> None:
    for threshold in (-1, -(2**70)):
        with pytest.raises(ValueError):
            tracker.start(threshold)
    for wrong_type in ("1", 1.0):
        with pytest.raises(TypeError):
            tracker.start(wrong_type)
    assert _pause_callbacks() == []
    assert tracker._state()["installed"] == 0

    tracker.start(5)
    with pytest.raises(ValueError):
        tracker.start(-1)
    assert tracker._state()["installed"] == 1
    assert tracker._state()["threshold_ns"] == 5

    # Past the int64 range, no pause is long enough to become an event.
    tracker.start(2**80)
    assert tracker._state()["threshold_ns"] == -1


def test_injection_callback_ignores_bad_arguments(tracker: ModuleType) -> None:
    tracker.start(0)
    callback: Callable[..., Any] = _pause_callback()
    callback("start", {"generation": 2})
    bad_calls: list[tuple[Any, ...]] = [
        (),
        ("stop",),
        ("stop", {"generation": 2}, None),
        (2, {"generation": 2}),
        (None, {"generation": 2}),
        (b"stop", {"generation": 2}),
        ("pause", {"generation": 2}),
        ("stop", None),
        ("stop", [("generation", 2)]),
        ("stop", {}),
        ("stop", {"generation": "2"}),
        ("stop", {"generation": 2.0}),
        ("stop", {"generation": -1}),
        ("stop", {"generation": 3}),
        ("stop", {"generation": 2**64}),
        ("stop", {"generation": -(2**64)}),
        ("start", {"generation": 2**64}),
        ("start", {"generation": -1}),
    ]
    for args in bad_calls:
        # partial() calls through a C vectorcall, as CPython's invoke_gc_callback does, so a callback that
        # returned NULL or left an exception set raises SystemError here. A plain call from Python can miss it.
        assert functools.partial(callback, *args)() is None, args

    state: dict[str, int] = tracker._state()
    # None of the bad stops took the planted start.
    assert state["starts_in_flight"] == 1
    assert state["skipped"] == 0
    assert state["event_count"] == 0
    assert (state["pause_count_0"], state["pause_count_1"], state["pause_count_2"]) == (0, 0, 0)


def test_injection_start_fails_without_a_gc_callbacks_list(
    tracker: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_callbacks: list[Any] = gc.callbacks
    with mock.patch.object(gc, "callbacks", tuple(real_callbacks)):
        with pytest.raises(RuntimeError, match="not a list"):
            tracker.start(None)
    assert tracker._state()["installed"] == 0
    assert _pause_callbacks() == []

    monkeypatch.delattr(gc, "callbacks")
    with pytest.raises(AttributeError):
        tracker.start(None)
    monkeypatch.undo()
    assert tracker._state()["installed"] == 0
    assert _pause_callbacks() == []

    # A failed restart also leaves the tracker stopped, not running on the old window.
    tracker.start(None)
    with mock.patch.object(gc, "callbacks", tuple(real_callbacks)):
        with pytest.raises(RuntimeError, match="not a list"):
            tracker.start(0)
    assert tracker._state()["installed"] == 0
    gc.collect(0)
    assert _empty(tracker.drain())


def test_injection_stop_failure_leaves_the_callback_inert(tracker: ModuleType) -> None:
    tracker.start(None)
    callback: Callable[..., Any] = _pause_callback()
    real_callbacks: list[Any] = gc.callbacks
    with mock.patch.object(gc, "callbacks", tuple(real_callbacks)):
        with pytest.raises(RuntimeError, match="not a list"):
            tracker.stop()
    assert tracker._state()["installed"] == 0
    assert _pause_callbacks() == [callback]

    # Still registered, but it records nothing.
    gc.collect(0)
    assert _empty(tracker.drain())

    # The next start finds the callback instead of adding a second one.
    tracker.start(None)
    assert _pause_callbacks() == [callback]
    gc.collect(0)
    assert tracker.drain().pause_count == (1, 0, 0)


@pytest.mark.skipif(not _testcapi_has("set_nomemory"), reason="needs _testcapi.set_nomemory")
@pytest.mark.subprocess()
def test_injection_start_fails_when_the_append_fails() -> None:
    import _testcapi
    import functools
    import gc
    from unittest import mock

    from ddtrace.internal.datadog.profiling.gc_pause import _gc_pause

    gc.disable()
    # Called through partial(), a C vectorcall, so a start() that returned with an exception set raises
    # SystemError.
    start: functools.partial[None] = functools.partial(_gc_pause.start, None)
    outcomes: list[bool] = []
    for failing_allocation in range(200):
        # Empty, so the append has to allocate.
        callbacks: list[object] = []
        with mock.patch.object(gc, "callbacks", callbacks):
            started: bool = True
            _testcapi.set_nomemory(failing_allocation, failing_allocation + 1)
            try:
                start()
            except MemoryError:
                started = False
            finally:
                _testcapi.remove_mem_hooks()
            installed: int = _gc_pause._state()["installed"]
            appended: int = len(callbacks)
            _gc_pause.stop()
        # A failed start() leaves the tracker stopped and appends nothing.
        assert (installed, appended) == ((1, 1) if started else (0, 0)), failing_allocation
        outcomes.append(started)
    # Some allocation failed, and past the last one start() succeeds.
    assert not all(outcomes) and outcomes[-1]


@pytest.mark.skipif(not _testcapi_has("set_nomemory"), reason="needs _testcapi.set_nomemory")
@pytest.mark.skipif(sys.version_info >= (3, 13), reason="From 3.13, removing a list item does not allocate")
@pytest.mark.subprocess()
def test_injection_failed_removal_leaves_the_callback_inert() -> None:
    import _testcapi
    import functools
    import gc
    from unittest import mock

    from ddtrace.internal.datadog.profiling.gc_pause import _gc_pause

    gc.disable()
    _gc_pause.start(None)
    callback: object = next(cb for cb in gc.callbacks if getattr(cb, "__name__", None) == "_ddtrace_gc_pause_callback")
    _gc_pause.stop()
    # Called through partial(), a C vectorcall, so a stop() that returned with an exception set raises
    # SystemError.
    stop: functools.partial[None] = functools.partial(_gc_pause.stop)
    outcomes: list[bool] = []
    for failing_allocation in range(200):
        # Two entries with room for eight, so removing one shrinks the list, which allocates.
        callbacks: list[object] = [None]
        callbacks.append(callback)
        with mock.patch.object(gc, "callbacks", callbacks):
            _gc_pause.start(None)
            stopped: bool = True
            _testcapi.set_nomemory(failing_allocation, failing_allocation + 1)
            try:
                stop()
            except MemoryError:
                stopped = False
            finally:
                _testcapi.remove_mem_hooks()
        # Either way the tracker stops recording. After a failure the callback stays registered, and inert.
        assert _gc_pause._state()["installed"] == 0, failing_allocation
        expected: list[object] = [None] if stopped else [None, callback]
        assert callbacks == expected, failing_allocation
        outcomes.append(stopped)
    assert not all(outcomes) and outcomes[-1]


@pytest.mark.skipif(
    sys.version_info >= (3, 12),
    reason="From 3.12 a collection runs between bytecodes, so none can run inside drain()",
)
def test_drain_during_drain_returns_none(tracker: ModuleType) -> None:
    nested: list[Any] = []

    class Cycle:
        def __init__(self) -> None:
            self.cycle: Cycle = self

        def __del__(self) -> None:
            nested.append(tracker.drain())

    tracker.start(None)
    Cycle()
    threshold: tuple[int, int, int] = gc.get_threshold()
    gc.set_threshold(1)
    gc.enable()
    try:
        # Its first allocation collects the cycle, and the finalizer drains again.
        window: Any = tracker.drain()
    finally:
        gc.disable()
        gc.set_threshold(*threshold)

    assert nested == [None]
    assert _empty(window)
    # The collection during the build landed in the new window.
    assert sum(tracker.drain().pause_count) >= 1


@pytest.mark.skipif(not _testcapi_has("set_nomemory"), reason="needs _testcapi.set_nomemory")
@pytest.mark.subprocess()
def test_injection_drain_failure_releases_locks_and_discards_the_window() -> None:
    import _testcapi
    import gc

    from ddtrace.internal.datadog.profiling.gc_pause import _gc_pause

    gc.disable()
    _gc_pause.start(0)
    failures: int = 0
    for failing_allocation in range(100):
        gc.collect(0)
        gc.collect(2)
        succeeded: bool = True
        _testcapi.set_nomemory(failing_allocation, failing_allocation + 1)
        try:
            # Quoted: this body runs as a script, which evaluates annotations, and Optional is only
            # imported at module level.
            window: "Optional[_gc_pause.Window]" = _gc_pause.drain()  # noqa: UP037
        except MemoryError:
            succeeded = False
        finally:
            _testcapi.remove_mem_hooks()

        if succeeded:
            # Past the build's last allocation, drain() succeeds.
            assert window is not None and len(window.events) == 2
            break
        failures += 1
        assert _gc_pause._state()["drain_busy"] == 0
        # The failed drain discarded its window and released both locks.
        after: "Optional[_gc_pause.Window]" = _gc_pause.drain()  # noqa: UP037
        assert after is not None
        assert after.events == () and after.pause_count == (0, 0, 0)
    else:
        raise AssertionError("drain() never succeeded")
    assert failures > 0


@pytest.mark.skipif(not _testcapi_has("run_in_subinterp"), reason="needs _testcapi.run_in_subinterp")
@pytest.mark.subprocess()
def test_injection_start_raises_outside_the_main_interpreter() -> None:
    import _testcapi
    import os
    import tempfile

    from ddtrace.internal.datadog.profiling.gc_pause import _gc_pause

    fd: int
    path: str
    fd, path = tempfile.mkstemp()
    # Load the extension by file, so the subinterpreter does not import the ddtrace package.
    code: str = f"""
import importlib.machinery
import importlib.util
import os

name = "ddtrace.internal.datadog.profiling.gc_pause._gc_pause"
loader = importlib.machinery.ExtensionFileLoader(name, {_gc_pause.__file__!r})
spec = importlib.util.spec_from_file_location(name, {_gc_pause.__file__!r}, loader=loader)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
results = []
for call in (lambda: module.start(None), module.stop, module.drain):
    try:
        call()
    except RuntimeError:
        results.append("RuntimeError")
    else:
        results.append("returned")
os.write({fd}, ",".join(results).encode())
"""
    try:
        assert _testcapi.run_in_subinterp(code) == 0
        with open(path) as f:
            assert f.read() == "RuntimeError,RuntimeError,RuntimeError"
    finally:
        os.close(fd)
        os.unlink(path)
    assert _gc_pause._state()["installed"] == 0


# From 3.12, fork() warns when ddtrace's own threads are running.
@pytest.mark.subprocess(env={"PYTHONWARNINGS": "ignore::DeprecationWarning"})
def test_real_fork_resets_state_in_the_child_only() -> None:
    import gc
    import os

    from ddtrace.internal.datadog.profiling.gc_pause import _gc_pause

    gc.disable()
    _gc_pause.start(None)
    gc.collect(0)
    # Plant a start, as a fork during a collection would leave one.
    next(cb for cb in gc.callbacks if getattr(cb, "__name__", None) == "_ddtrace_gc_pause_callback")(
        "start", {"generation": 2}
    )
    before: dict[str, int] = _gc_pause._state()
    assert before["starts_in_flight"] == 1
    assert before["pause_count_0"] == 1

    pid: int = os.fork()
    if pid == 0:
        status: int = 1
        try:
            _gc_pause.reset_after_fork()
            child: dict[str, int] = _gc_pause._state()
            assert child["installed"] == 1
            assert child["starts_in_flight"] == 0
            assert child["pause_count_0"] == 0
            gc.collect(0)
            drained: "Optional[_gc_pause.Window]" = _gc_pause.drain()  # noqa: UP037
            assert drained is not None and drained.pause_count == (1, 0, 0)
            status = 0
        finally:
            os._exit(status)

    wait_status: int = os.waitpid(pid, 0)[1]
    assert os.WIFEXITED(wait_status) and os.WEXITSTATUS(wait_status) == 0
    assert _gc_pause._state() == before


@pytest.mark.skipif(
    not GEVENT_COMPATIBLE_WITH_PYTHON_VERSION,
    reason=f"gevent is not compatible with Python {'.'.join(map(str, tuple(sys.version_info)[:3]))}",
)
@pytest.mark.subprocess()
def test_gevent_collection_reports_os_thread_ids() -> None:
    from gevent import monkey

    monkey.patch_all()

    import _thread
    import gc

    import gevent

    from ddtrace.internal.datadog.profiling.gc_pause import _gc_pause

    gc.disable()
    _gc_pause.start(0)
    greenlet_ids: list[int] = []

    def collect() -> None:
        greenlet_ids.append(_thread.get_ident())
        gc.collect(0)

    gevent.spawn(collect).join()

    window: "Optional[_gc_pause.Window]" = _gc_pause.drain()  # noqa: UP037
    assert window is not None and len(window.events) == 1
    thread_id: int = window.events[0][3]
    native_thread_id: int = window.events[0][4]
    assert thread_id == monkey.get_original("_thread", "get_ident")()
    assert native_thread_id == monkey.get_original("_thread", "get_native_id")()
    # gevent's _thread.get_ident returns the greenlet's id.
    assert greenlet_ids != [thread_id]

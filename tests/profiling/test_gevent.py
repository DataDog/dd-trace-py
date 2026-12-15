"""Tests for ddtrace/profiling/_gevent.py task-linkage helpers."""

import os
import sys

import pytest


GEVENT_COMPATIBLE_WITH_PYTHON_VERSION = os.getenv("DD_PROFILE_TEST_GEVENT", False) and (
    sys.version_info < (3, 11, 9) or sys.version_info >= (3, 12, 5)
)


@pytest.mark.skipif(
    not GEVENT_COMPATIBLE_WITH_PYTHON_VERSION,
    reason=f"gevent is not compatible with Python {'.'.join(map(str, tuple(sys.version_info)[:3]))}",
)
@pytest.mark.subprocess()
def test_untrack_parent_before_child_removes_native_links() -> None:
    """Untracking a parent greenlet before its linked child removes the native links of both."""
    from ddtrace.internal.datadog.profiling.stack import _stack
    from ddtrace.profiling import _gevent

    parent_id, child_id = 100001, 100002
    before = _stack._greenlet_link_counts()
    for greenlet_id in (parent_id, child_id):
        _stack.track_greenlet(greenlet_id, "greenlet", _gevent.FRAME_NOT_SET)
        _gevent._tracked_greenlets.add(greenlet_id)

    _gevent.link_greenlets(child_id, parent_id)
    assert _stack._greenlet_link_counts() == (before[0] + 1, before[1] + 1)

    _gevent._untrack_greenlet_by_id(parent_id)
    assert _stack._greenlet_link_counts() == before, "untracked parent kept its child's link"

    _gevent._untrack_greenlet_by_id(child_id)
    assert child_id not in _gevent._tracked_greenlets
    assert _stack._greenlet_link_counts() == before


@pytest.mark.skipif(
    not GEVENT_COMPATIBLE_WITH_PYTHON_VERSION,
    reason=f"gevent is not compatible with Python {'.'.join(map(str, tuple(sys.version_info)[:3]))}",
)
@pytest.mark.subprocess()
def test_untrack_parents_removes_only_their_links() -> None:
    """Untracking parents removes the links of their children and keeps the links of other parents.

    The native module keeps each parent's children, so that untracking a parent does not scan every link (see
    GreenletLinksRecordEachTrackedChildOnce in the native stack tests).
    """
    from ddtrace.internal.datadog.profiling.stack import _stack
    from ddtrace.profiling import _gevent

    n = 200
    parent_ids = list(range(200001, 200001 + n))
    child_ids = list(range(300001, 300001 + n))
    other_parent_id, other_child_id = 400001, 400002

    before = _stack._greenlet_link_counts()
    for greenlet_id in parent_ids + child_ids + [other_parent_id, other_child_id]:
        _stack.track_greenlet(greenlet_id, "greenlet", _gevent.FRAME_NOT_SET)
        _gevent._tracked_greenlets.add(greenlet_id)
    for child_id, parent_id in zip(child_ids, parent_ids):
        _gevent.link_greenlets(child_id, parent_id)
    _gevent.link_greenlets(other_child_id, other_parent_id)
    assert _stack._greenlet_link_counts() == (before[0] + n + 1, before[1] + n + 1)

    # The parents finish first, e.g. because their joins timed out.
    for parent_id in parent_ids:
        _gevent._untrack_greenlet_by_id(parent_id)
    assert _stack._greenlet_link_counts() == (before[0] + 1, before[1] + 1), "untracked parents kept links"

    for greenlet_id in child_ids + [other_parent_id, other_child_id]:
        _gevent._untrack_greenlet_by_id(greenlet_id)
    assert _stack._greenlet_link_counts() == before


@pytest.mark.skipif(
    not GEVENT_COMPATIBLE_WITH_PYTHON_VERSION,
    reason=f"gevent is not compatible with Python {'.'.join(map(str, tuple(sys.version_info)[:3]))}",
)
@pytest.mark.subprocess(ddtrace_run=True)
def test_untrack_parent_before_child_no_keyerror_real_greenlets() -> None:
    """Regression test: no KeyError when a timed-out joiner is untracked before the joined greenlet.

    When a greenlet calls .join() with a Timeout, the joiner can exit before
    the joined greenlet finishes, so it is untracked before the greenlet linked to it.
    """
    from unittest.mock import patch

    import gevent
    import gevent.monkey

    gevent.monkey.patch_all()

    from ddtrace.profiling import _gevent as _gevent_module
    from ddtrace.profiling._gevent import Greenlet

    caught: list[Exception] = []
    original = _gevent_module._untrack_greenlet_by_id

    def _spy(greenlet_id: int) -> None:
        try:
            original(greenlet_id)
        except KeyError as e:
            caught.append(e)
            raise

    with patch.object(_gevent_module, "_untrack_greenlet_by_id", _spy):

        def slow_task() -> None:
            gevent.sleep(0.5)

        def joiner() -> None:
            slow = Greenlet.spawn(slow_task)
            try:
                with gevent.Timeout(0.05):
                    slow.join()
            except gevent.Timeout:
                pass

        g = Greenlet.spawn(joiner)
        g.join()
        gevent.sleep(1.0)

    assert not caught, f"KeyError raised during untrack: {caught[0]}"


@pytest.mark.skipif(
    not GEVENT_COMPATIBLE_WITH_PYTHON_VERSION,
    reason=f"gevent is not compatible with Python {'.'.join(map(str, tuple(sys.version_info)[:3]))}",
)
@pytest.mark.subprocess()
def test_joinall_links_to_calling_greenlet_not_hub() -> None:
    """joinall must link joined greenlets to the *calling* Greenlet, not the Hub.

    Previously ``isinstance(current_greenlet, greenlet)`` was used as the guard,
    which is True for ALL gevent Greenlets (they inherit from greenlet), so the
    parent was always replaced with the Hub regardless of which greenlet called
    joinall.
    """
    from unittest.mock import patch

    import gevent
    from gevent import thread

    from ddtrace.profiling import _gevent as _gevent_module

    links: list[tuple[int, int]] = []

    def _capture_link(child_id: int, parent_id: int) -> None:
        links.append((child_id, parent_id))

    child_greenlet = gevent.spawn(gevent.sleep, 1000)
    try:
        result: list[tuple[int, int]] = []

        def caller() -> None:
            caller_id = thread.get_ident(gevent.getcurrent())
            with patch.object(_gevent_module, "link_greenlets", side_effect=_capture_link):
                with patch.object(_gevent_module, "_gevent_joinall", return_value=[]):
                    _gevent_module.joinall([child_greenlet])
            result.append((caller_id, thread.get_ident(child_greenlet)))

        caller_greenlet = gevent.spawn(caller)
        caller_greenlet.join(timeout=5)

        assert result, "caller greenlet did not finish"
        caller_id, child_id = result[0]
        assert links, "link_greenlets was never called"
        linked_child, linked_parent = links[0]
        assert linked_child == child_id
        assert linked_parent == caller_id, (
            f"Expected parent={caller_id} (calling Greenlet), got parent={linked_parent} "
            f"(Hub id={thread.get_ident(gevent.hub.get_hub())})"
        )
    finally:
        child_greenlet.kill()


@pytest.mark.skipif(
    not GEVENT_COMPATIBLE_WITH_PYTHON_VERSION,
    reason=f"gevent is not compatible with Python {'.'.join(map(str, tuple(sys.version_info)[:3]))}",
)
@pytest.mark.subprocess()
def test_wait_wrapper_links_via_keyword_objects_arg() -> None:
    """wait_wrapper must detect greenlets passed as the ``objects`` keyword argument.

    Previously the fallback used ``kwargs.get("args", [])`` instead of
    ``kwargs.get("objects", [])``, so calling ``gevent.wait(objects=[...])``
    silently skipped all greenlet linking.
    """
    from unittest.mock import patch

    import gevent
    from gevent import thread

    from ddtrace.profiling import _gevent as _gevent_module

    links: list[tuple[int, int]] = []

    def _capture_link(child_id: int, parent_id: int) -> None:
        links.append((child_id, parent_id))

    child_greenlet = gevent.spawn(gevent.sleep, 1000)
    try:
        with patch.object(_gevent_module, "link_greenlets", side_effect=_capture_link):
            wrapped = _gevent_module.wait_wrapper(lambda *a, **kw: None)
            wrapped(objects=[child_greenlet])

        assert links, "link_greenlets was never called when 'objects' passed as keyword argument"
        linked_child, _ = links[0]
        assert linked_child == thread.get_ident(child_greenlet)
    finally:
        child_greenlet.kill()


@pytest.mark.skipif(
    not GEVENT_COMPATIBLE_WITH_PYTHON_VERSION,
    reason=f"gevent is not compatible with Python {'.'.join(map(str, tuple(sys.version_info)[:3]))}",
)
@pytest.mark.subprocess()
def test_wait_wrapper_links_to_calling_greenlet_not_hub() -> None:
    """wait_wrapper must link to the *calling* Greenlet, not the Hub."""
    from unittest.mock import patch

    import gevent
    from gevent import thread

    from ddtrace.profiling import _gevent as _gevent_module

    links: list[tuple[int, int]] = []

    def _capture_link(child_id: int, parent_id: int) -> None:
        links.append((child_id, parent_id))

    child_greenlet = gevent.spawn(gevent.sleep, 1000)
    try:
        result: list[tuple[int, int]] = []

        def caller() -> None:
            caller_id = thread.get_ident(gevent.getcurrent())
            with patch.object(_gevent_module, "link_greenlets", side_effect=_capture_link):
                wrapped = _gevent_module.wait_wrapper(lambda *a, **kw: None)
                wrapped([child_greenlet])
            result.append((caller_id, thread.get_ident(child_greenlet)))

        caller_greenlet = gevent.spawn(caller)
        caller_greenlet.join(timeout=5)

        assert result, "caller greenlet did not finish"
        caller_id, child_id = result[0]
        assert links, "link_greenlets was never called"
        linked_child, linked_parent = links[0]
        assert linked_child == child_id
        assert linked_parent == caller_id, (
            f"Expected parent={caller_id} (calling Greenlet), got parent={linked_parent} "
            f"(Hub id={thread.get_ident(gevent.hub.get_hub())})"
        )
    finally:
        child_greenlet.kill()


@pytest.mark.skipif(
    not GEVENT_COMPATIBLE_WITH_PYTHON_VERSION,
    reason=f"gevent is not compatible with Python {'.'.join(map(str, tuple(sys.version_info)[:3]))}",
)
@pytest.mark.subprocess()
def test_patch_is_idempotent() -> None:
    import gevent
    from greenlet import gettrace

    from ddtrace.profiling import _gevent

    _gevent.patch()
    assert gettrace() is _gevent.greenlet_tracer
    assert _gevent.greenlet_tracer not in _gevent._original_greenlet_tracers.values()

    _gevent.patch()
    assert _gevent.greenlet_tracer not in _gevent._original_greenlet_tracers.values(), (
        "the second patch chained the tracer to itself"
    )

    gevent.joinall([gevent.spawn(lambda: gevent.sleep(0)) for _ in range(3)])
    assert gettrace() is _gevent.greenlet_tracer, "the greenlet tracer was uninstalled"


@pytest.mark.skipif(
    not GEVENT_COMPATIBLE_WITH_PYTHON_VERSION,
    reason=f"gevent is not compatible with Python {'.'.join(map(str, tuple(sys.version_info)[:3]))}",
)
@pytest.mark.subprocess()
def test_patch_installs_tracer_in_each_native_thread() -> None:
    import threading
    import typing as t

    from greenlet import gettrace

    from ddtrace.profiling import _gevent

    _gevent.patch()
    assert gettrace() is _gevent.greenlet_tracer

    thread_tracers: list[t.Optional[_gevent.TraceCallback]] = []

    def target() -> None:
        assert gettrace() is None
        _gevent.patch()
        thread_tracers.append(t.cast(t.Optional[_gevent.TraceCallback], gettrace()))

    thread = threading.Thread(target=target)
    thread.start()
    thread.join()

    assert thread_tracers == [_gevent.greenlet_tracer], "the tracer was not installed in the other native thread"
    assert _gevent.greenlet_tracer not in _gevent._original_greenlet_tracers.values()


@pytest.mark.skipif(
    not GEVENT_COMPATIBLE_WITH_PYTHON_VERSION,
    reason=f"gevent is not compatible with Python {'.'.join(map(str, tuple(sys.version_info)[:3]))}",
)
@pytest.mark.subprocess()
def test_unpatch_then_patch() -> None:
    import typing as t

    import gevent
    from greenlet import gettrace
    from greenlet import settrace

    from ddtrace.profiling import _gevent

    events: list[str] = []

    def user_tracer(event: str, args: t.Any) -> None:
        events.append(event)

    settrace(user_tracer)

    _gevent.patch()
    assert gettrace() is _gevent.greenlet_tracer

    _gevent.unpatch()
    assert gettrace() is user_tracer, "unpatch did not restore the original tracer"
    assert gevent.spawn == _gevent._Greenlet.spawn
    assert gevent.Greenlet is _gevent._Greenlet

    _gevent.patch()
    assert gettrace() is _gevent.greenlet_tracer, "the tracer was not reinstalled after unpatch"
    assert gevent.spawn == _gevent.Greenlet.spawn
    assert gevent.Greenlet is _gevent.Greenlet
    assert _gevent.greenlet_tracer not in _gevent._original_greenlet_tracers.values()

    events.clear()
    gevent.joinall([gevent.spawn(lambda: gevent.sleep(0)) for _ in range(3)])
    assert "switch" in events, "the original tracer is not chained after re-patch"
    assert gettrace() is _gevent.greenlet_tracer


@pytest.mark.skipif(
    not GEVENT_COMPATIBLE_WITH_PYTHON_VERSION,
    reason=f"gevent is not compatible with Python {'.'.join(map(str, tuple(sys.version_info)[:3]))}",
)
@pytest.mark.subprocess()
def test_unpatch_then_patch_with_tracer_installed_on_top() -> None:
    import typing as t

    import gevent
    from greenlet import gettrace
    from greenlet import settrace

    from ddtrace.profiling import _gevent
    from ddtrace.profiling._gevent import TraceCallback

    base_events: list[str] = []

    def base_tracer(event: str, args: t.Any) -> None:
        base_events.append(event)

    settrace(base_tracer)

    _gevent.patch()
    assert gettrace() is _gevent.greenlet_tracer

    events: list[str] = []
    previous_tracer: t.Optional[TraceCallback] = None

    def user_tracer(event: str, args: t.Any) -> None:
        events.append(event)
        if previous_tracer is not None:
            previous_tracer(event, args)

    previous_tracer = t.cast(TraceCallback, settrace(user_tracer))
    assert previous_tracer is _gevent.greenlet_tracer

    _gevent.unpatch()
    assert gettrace() is user_tracer, "unpatch removed a tracer that it did not install"
    assert _gevent._original_greenlet_tracers.get(_gevent._get_native_thread_ident()) is base_tracer

    tracked: list[bool] = []

    def worker() -> None:
        gevent.sleep(0)
        tracked.append(gevent.thread.get_ident(gevent.getcurrent()) in _gevent._tracked_greenlets)

    events.clear()
    base_events.clear()
    gevent.joinall([gevent.spawn(worker) for _ in range(3)])
    assert "switch" in events
    assert "switch" in base_events, "the greenlet tracer does not forward events after unpatch"
    assert tracked == [False] * 3, "the greenlet tracer still tracks greenlets after unpatch"

    _gevent.patch()
    assert gettrace() is user_tracer, "patch installed the greenlet tracer again"
    assert _gevent.greenlet_tracer not in _gevent._original_greenlet_tracers.values()

    events.clear()
    base_events.clear()
    tracked.clear()
    gevent.joinall([gevent.spawn(worker) for _ in range(3)])
    assert "switch" in events
    assert "switch" in base_events, "the greenlet tracer does not forward events after re-patch"
    assert gettrace() is user_tracer, "the tracer chain was uninstalled (likely by a recursion error)"
    assert tracked == [True] * 3, "the greenlet tracer does not track greenlets after re-patch"


@pytest.mark.skipif(
    not GEVENT_COMPATIBLE_WITH_PYTHON_VERSION,
    reason=f"gevent is not compatible with Python {'.'.join(map(str, tuple(sys.version_info)[:3]))}",
)
@pytest.mark.subprocess(ddtrace_run=True, out=None, err=None)
def test_joining_finished_greenlets_leaves_no_parent_links() -> None:
    import gevent.monkey

    gevent.monkey.patch_all()

    import gevent

    from ddtrace.internal.datadog.profiling.stack import _stack
    from ddtrace.profiling import profiler

    p = profiler.Profiler()
    p.start()
    try:
        before = _stack._greenlet_link_counts()
        greenlets = [gevent.spawn(gevent.sleep, 0) for _ in range(100)]
        while not all(g.dead for g in greenlets):
            gevent.sleep(0.01)
        gevent.sleep(0)  # let the hub run the links that untrack the finished greenlets
        gevent.joinall(greenlets)
        after = _stack._greenlet_link_counts()
    finally:
        p.stop()

    # Each pair is (greenlets linked to a parent, parent greenlets).
    assert after == before, f"parent links before joining: {before}, after: {after}"


@pytest.mark.skipif(
    not GEVENT_COMPATIBLE_WITH_PYTHON_VERSION,
    reason=f"gevent is not compatible with Python {'.'.join(map(str, tuple(sys.version_info)[:3]))}",
)
@pytest.mark.subprocess(ddtrace_run=True, out=None, err=None)
def test_join_links_greenlet_started_with_start() -> None:
    import gevent.monkey

    gevent.monkey.patch_all()

    import gevent
    from gevent import thread

    from ddtrace.internal.datadog.profiling.stack import _stack
    from ddtrace.profiling import _gevent
    from ddtrace.profiling import profiler

    seen_links: list[tuple[int, int]] = []

    def work() -> None:
        seen_links.append(_stack._greenlet_link_counts())

    p = profiler.Profiler()
    p.start()
    try:
        before = _stack._greenlet_link_counts()
        g = gevent.Greenlet(work)
        g.start()
        g.join()
        gevent.sleep(0)  # let the hub run the links that untrack the finished greenlet
        tracked = thread.get_ident(g) in _gevent._tracked_greenlets
        after = _stack._greenlet_link_counts()
    finally:
        p.stop()

    # Each pair is (greenlets linked to a parent, parent greenlets).
    linked = (before[0] + 1, before[1] + 1)
    assert seen_links == [linked], f"links seen by the greenlet: {seen_links}, before joining: {before}"
    assert not tracked, "the finished greenlet is still tracked"
    assert after == before, f"parent links before joining: {before}, after the greenlet finished: {after}"

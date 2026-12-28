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
def test_untrack_parent_before_child_no_keyerror() -> None:
    """Untracking a parent greenlet before its linked child must not raise KeyError.

    When _untrack_greenlet_by_id(parent) is called, the parent's entry in _parent_greenlet_children
    is popped. If the child is later untracked and tries to update that entry,
    a KeyError was raised. This test verifies the fix, and that untracking the parent
    also unlinks its children.
    """
    from unittest.mock import patch

    from ddtrace.profiling import _gevent as _gevent_module

    saved_tracked = set(_gevent_module._tracked_greenlets)
    saved_children = dict(_gevent_module._parent_greenlet_children)
    saved_map = dict(_gevent_module._greenlet_parent_map)

    try:
        with patch.object(_gevent_module, "stack") as mock_stack:
            parent_id, child_id, other_parent_id, untracked_id = 100001, 100002, 100003, 100004
            _gevent_module._tracked_greenlets.update({parent_id, child_id, other_parent_id})
            _gevent_module.link_greenlets(untracked_id, parent_id)

            assert untracked_id not in _gevent_module._greenlet_parent_map, "untracked greenlet was linked"
            mock_stack.link_greenlets.assert_not_called()

            # Re-linking moves the child to its new parent and counts it once.
            _gevent_module.link_greenlets(child_id, other_parent_id)
            _gevent_module.link_greenlets(child_id, parent_id)
            _gevent_module.link_greenlets(child_id, parent_id)

            assert _gevent_module._parent_greenlet_children.get(parent_id) == {child_id}
            assert other_parent_id not in _gevent_module._parent_greenlet_children, "old parent kept its child"

            _gevent_module._untrack_greenlet_by_id(parent_id)

            assert parent_id not in _gevent_module._tracked_greenlets
            assert parent_id not in _gevent_module._parent_greenlet_children
            assert child_id not in _gevent_module._greenlet_parent_map, "untracked parent kept its child's link"
            mock_stack.unlink_greenlet.assert_called_once_with(child_id)

            _gevent_module._untrack_greenlet_by_id(child_id)

            assert child_id not in _gevent_module._tracked_greenlets
            assert child_id not in _gevent_module._greenlet_parent_map
            assert parent_id not in _gevent_module._parent_greenlet_children
    finally:
        _gevent_module._tracked_greenlets.clear()
        _gevent_module._tracked_greenlets.update(saved_tracked)
        _gevent_module._parent_greenlet_children.clear()
        _gevent_module._parent_greenlet_children.update(saved_children)
        _gevent_module._greenlet_parent_map.clear()
        _gevent_module._greenlet_parent_map.update(saved_map)


@pytest.mark.skipif(
    not GEVENT_COMPATIBLE_WITH_PYTHON_VERSION,
    reason=f"gevent is not compatible with Python {'.'.join(map(str, tuple(sys.version_info)[:3]))}",
)
@pytest.mark.subprocess()
def test_untrack_parents_does_not_scan_other_links() -> None:
    """Untracking a parent only visits its own children, not every link of the process."""
    from unittest.mock import patch

    from ddtrace.profiling import _gevent as _gevent_module

    class ScanCountingDict(dict[int, int]):
        """Counts the entries visited when iterating it."""

        scanned = 0

        def __iter__(self):
            for key in super().__iter__():
                ScanCountingDict.scanned += 1
                yield key

        def items(self):
            return [(key, self[key]) for key in self]

        def keys(self):
            return list(self)

        def values(self):
            return [self[key] for key in self]

    n = 200
    parent_ids = list(range(200001, 200001 + n))
    child_ids = list(range(300001, 300001 + n))

    with (
        patch.object(_gevent_module, "stack") as mock_stack,
        patch.object(_gevent_module, "_greenlet_parent_map", ScanCountingDict()),
    ):
        _gevent_module._tracked_greenlets.update(parent_ids + child_ids)
        for child_id, parent_id in zip(child_ids, parent_ids):
            _gevent_module.link_greenlets(child_id, parent_id)

        # The parents finish first, e.g. because their joins timed out.
        for parent_id in parent_ids:
            _gevent_module._untrack_greenlet_by_id(parent_id)

        assert ScanCountingDict.scanned == 0, f"untracking {n} parents scanned {ScanCountingDict.scanned} links"
        assert not _gevent_module._greenlet_parent_map
        assert not _gevent_module._parent_greenlet_children
        assert mock_stack.unlink_greenlet.call_count == n


@pytest.mark.skipif(
    not GEVENT_COMPATIBLE_WITH_PYTHON_VERSION,
    reason=f"gevent is not compatible with Python {'.'.join(map(str, tuple(sys.version_info)[:3]))}",
)
@pytest.mark.subprocess(ddtrace_run=True)
def test_untrack_parent_before_child_no_keyerror_real_greenlets() -> None:
    """Regression test: no KeyError when a timed-out joiner is untracked before the joined greenlet.

    When a greenlet calls .join() with a Timeout, the joiner can exit before
    the joined greenlet finishes. This causes _untrack_greenlet_by_id(joiner)
    to pop joiner's _parent_greenlet_children entry, after which untracking the
    joined greenlet would raise KeyError trying to decrement that entry.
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

    from ddtrace.profiling import _gevent
    from ddtrace.profiling import profiler

    def links() -> tuple[int, int]:
        return len(_gevent._greenlet_parent_map), sum(map(len, _gevent._parent_greenlet_children.values()))

    p = profiler.Profiler()
    p.start()
    try:
        before = links()
        greenlets = [gevent.spawn(gevent.sleep, 0) for _ in range(100)]
        while not all(g.dead for g in greenlets):
            gevent.sleep(0.01)
        gevent.sleep(0)  # let the hub run the links that untrack the finished greenlets
        gevent.joinall(greenlets)
        after = links()
    finally:
        p.stop()

    # Each pair is (_greenlet_parent_map entries, children in _parent_greenlet_children).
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

    from ddtrace.profiling import _gevent
    from ddtrace.profiling import profiler

    parents: list[object] = []

    def work() -> None:
        parents.append(_gevent._greenlet_parent_map.get(thread.get_ident(gevent.getcurrent())))

    p = profiler.Profiler()
    p.start()
    try:
        g = gevent.Greenlet(work)
        g.start()
        g.join()
        gevent.sleep(0)  # let the hub run the links that untrack the finished greenlet
        joiner_id = thread.get_ident(gevent.getcurrent())
        child_id = thread.get_ident(g)
        leftover = (child_id in _gevent._tracked_greenlets, child_id in _gevent._greenlet_parent_map)
    finally:
        p.stop()

    assert parents == [joiner_id], f"parent link seen by the greenlet: {parents}, joiner: {joiner_id}"
    assert leftover == (False, False), f"(tracked, linked) after the greenlet finished: {leftover}"


@pytest.mark.skipif(
    not GEVENT_COMPATIBLE_WITH_PYTHON_VERSION,
    reason=f"gevent is not compatible with Python {'.'.join(map(str, tuple(sys.version_info)[:3]))}",
)
@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_main_greenlet_work_is_attributed_to_main_greenlet",
        _DD_PROFILING_STACK_ADAPTIVE_SAMPLING_ENABLED="0",
    ),
    err=None,
)
def test_main_greenlet_work_is_attributed_to_main_greenlet() -> None:
    from gevent import monkey

    monkey.patch_all()

    import os
    import time
    import typing as t

    import gevent

    from ddtrace.profiling import _gevent
    from ddtrace.profiling import profiler
    from tests.profiling.collector import pprof_utils

    def main_greenlet_busy_work(cpu_s: float) -> None:
        # The first gevent.sleep(0) switches to the hub, which tracks both the hub and the main greenlet.
        cpu_deadline = time.thread_time() + cpu_s
        next_yield = time.thread_time()
        while (now := time.thread_time()) < cpu_deadline:
            if now >= next_yield:
                gevent.sleep(0)
                next_yield = time.thread_time() + 0.01

    p = profiler.Profiler()
    p.start()
    try:
        cpu_start = time.thread_time()
        main_greenlet_busy_work(1.0)
        busy_work_cpu_ns = (time.thread_time() - cpu_start) * 1e9
    finally:
        p.stop()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    cpu_time_index = pprof_utils.get_sample_type_index(profile, "cpu-time")
    cpu_ns_by_task: dict[t.Optional[str], int] = {}
    for sample in pprof_utils.get_samples_with_function(profile, profile.sample, main_greenlet_busy_work.__name__):
        task_name = pprof_utils.get_str_label(profile, sample, "task name")
        cpu_ns_by_task[task_name] = cpu_ns_by_task.get(task_name, 0) + sample.value[cpu_time_index]
    hub_cpu_ns = sum(
        sample.value[cpu_time_index]
        for sample in profile.sample
        if pprof_utils.get_str_label(profile, sample, "task name") == "Hub"
    )
    summary = (
        f"the busy work used {busy_work_cpu_ns / 1e6:.0f} ms of CPU; CPU (ms) of its samples by task: "
        f"{ {k: v / 1e6 for k, v in cpu_ns_by_task.items()} }; CPU of all hub samples: {hub_cpu_ns / 1e6:.0f} ms"
    )

    # Each sample carries the CPU used since the previous one, so the profile has about 1 s of CPU in about 100
    # samples: nearly all of it under the main greenlet, and almost none under the hub.
    assert cpu_ns_by_task.get(_gevent.MAIN_GREENLET_NAME, 0) >= 0.5 * busy_work_cpu_ns, summary
    assert hub_cpu_ns <= 0.25 * busy_work_cpu_ns, summary

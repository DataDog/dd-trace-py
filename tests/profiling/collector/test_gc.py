"""Tests for the GC observability collector.

The native tracker it reads has its own tests in test_gc_pause.py, and its Python-free core in
ddtrace/internal/datadog/profiling/stack/test/test_gc_pause_core.cpp: the event cap, lock
contention, and a fork while another thread holds the lock.
"""

from __future__ import annotations

import gc
import pickle
from typing import Any
from typing import Callable
from typing import Iterator
from typing import Optional
from unittest import mock

import pytest

from ddtrace.internal import forksafe
from ddtrace.internal.datadog.profiling import gc_pause
from ddtrace.internal.datadog.profiling.gc_pause import _gc_pause
from ddtrace.internal.runtime.gc_monitor import GCPauseMonitor
from ddtrace.internal.runtime.gc_monitor import gc_pause_monitor
import ddtrace.profiling.collector.gc as gc_collector
from ddtrace.profiling.collector.gc import GCCollector


def _pause_callbacks() -> list[Any]:
    return [cb for cb in gc.callbacks if getattr(cb, "__name__", None) == "_ddtrace_gc_pause_callback"]


def _pause_counts() -> tuple[int, int, int]:
    state: dict[str, int] = _gc_pause._state()
    return (state["pause_count_0"], state["pause_count_1"], state["pause_count_2"])


@pytest.fixture
def gc_disabled() -> Iterator[None]:
    """Automatic collections off, so the tracker only sees the collections a test runs."""
    was_enabled: bool = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


@pytest.fixture(autouse=True)
def _isolate_pause_tracker() -> Iterator[None]:
    """Clear the sticky GC pause callback between tests.

    stop() leaves the callback registered but inert. Without cleanup, a later
    test that expects an empty gc.callbacks list fails under randomized order.
    """

    def reset() -> None:
        _gc_pause.stop()
        for callback in _pause_callbacks():
            gc.callbacks.remove(callback)
        _gc_pause.drain()

    reset()
    try:
        yield
    finally:
        reset()


def test_start_installs_and_stop_deactivates_hooks() -> None:
    monitor: GCPauseMonitor = gc_pause_monitor()
    orig: Callable[..., int] = gc.collect
    col: GCCollector = GCCollector()
    assert _pause_callbacks() == []
    col.start()
    try:
        callbacks: list[Any] = _pause_callbacks()
        assert len(callbacks) == 1
        assert _gc_pause._state()["installed"] == 1
        # Only the native tracker's entry: the collector adds neither one of its own nor the runtime metrics monitor's.
        assert monitor._gc_hook not in gc.callbacks
        assert not any(isinstance(getattr(cb, "__self__", None), GCCollector) for cb in gc.callbacks)
        assert gc.collect is not orig
    finally:
        col.stop()
    # stop() leaves the native callback registered but inert.
    assert _pause_callbacks() == callbacks
    assert _gc_pause._state()["installed"] == 0
    assert gc.collect is orig
    # A restart reuses the callback instead of adding a second one.
    col.start()
    try:
        assert _pause_callbacks() == callbacks
    finally:
        col.stop()
    assert _pause_callbacks() == callbacks
    assert gc_collector._reset_after_fork in forksafe._registry_child_wrappers


def test_stop_preserves_later_gc_collect_wrapper() -> None:
    orig: Callable[..., int] = gc.collect
    col: GCCollector = GCCollector()
    col.start()
    patched: Callable[..., int] = gc.collect

    def later_wrapper(generation: int = 2) -> int:
        return patched(generation)

    gc.collect = later_wrapper
    try:
        col.stop()
        assert gc.collect is later_wrapper
        # Restart must not re-wrap the later wrapper (that cycles through the
        # old bound _patched_collect and raises RecursionError on collect).
        col.start()
        try:
            collected: int = gc.collect()
            assert isinstance(collected, int)
            assert col._explicit_count == 1
        finally:
            col.stop()
        assert gc.collect is later_wrapper
    finally:
        gc.collect = orig


def test_reset_after_fork_clears_in_flight_state(gc_disabled: None) -> None:
    col: GCCollector = GCCollector()
    col.start()
    try:
        gc.collect()
        # Stands in for a collection another thread was running when the process forked.
        _pause_callbacks()[0]("start", {"generation": 1})
        assert _gc_pause._state()["starts_in_flight"] == 1
        assert _pause_counts() == (0, 0, 1)
        assert col._explicit_count == 1

        reset: Iterator[None] = gc_collector._reset_after_fork()
        next(reset)
        state: dict[str, int] = _gc_pause._state()
        assert state["starts_in_flight"] == 0
        assert _pause_counts() == (0, 0, 0)
        assert col._explicit_count == 0
        # The child's gc.callbacks still holds the callback, so the tracker keeps recording there.
        assert state["installed"] == 1
        gc.collect(0)
        assert _pause_counts() == (1, 0, 0)
        with pytest.raises(StopIteration):
            next(reset)
    finally:
        col.stop()


def test_explicit_collects_counted_on_config_sample() -> None:
    col: GCCollector = GCCollector()
    col.start()
    try:
        gc.collect()
        gc.collect(0)
        assert col._explicit_count == 2
        # The gc.config sample comes last and carries the window's explicit calls in gc-samples.
        config_handle: mock.MagicMock = _snapshot_handles(col, _window())[-1]
        config_handle.push_frame.assert_called_once_with("gc.config", "gc", 0, 0)
        config_handle.push_gc_time.assert_called_once_with(0, 2)
        config_handle.flush_sample.assert_called_once()
        assert col._explicit_count == 0
    finally:
        col.stop()


def _window(
    pause_count: tuple[int, int, int] = (0, 0, 0),
    pause_total_ns: tuple[int, int, int] = (0, 0, 0),
) -> gc_pause.Window:
    return _gc_pause.Window((pause_count, pause_total_ns, (), 0, 0, 0))


def _snapshot_handles(col: GCCollector, window: Optional[gc_pause.Window]) -> list[mock.MagicMock]:
    """The sample handles snapshot() fills from a drained window."""
    handles: list[mock.MagicMock] = []

    def make_handle() -> mock.MagicMock:
        h: mock.MagicMock = mock.MagicMock()
        handles.append(h)
        return h

    with (
        mock.patch.object(gc_pause, "drain", return_value=window),
        mock.patch.object(gc_collector, "ddup") as mock_ddup,
    ):
        mock_ddup.SampleHandle.side_effect = make_handle
        col.snapshot()
    return handles


def test_drained_pause_records_pause_gc_time() -> None:
    handles: list[mock.MagicMock] = _snapshot_handles(GCCollector(), _window((1, 0, 0), (1000, 0, 0)))

    assert len(handles) == 2
    pause_handle: mock.MagicMock = handles[0]
    pause_handle.push_gc_time.assert_called_once_with(1000, 1)
    pause_handle.push_walltime.assert_not_called()
    pause_handle.push_frame.assert_called_once_with("gc.collect[gen=0]", "gc", 0, 0)
    pause_handle.flush_sample.assert_called_once()
    pause_handle.push_alloc.assert_not_called()
    config_handle: mock.MagicMock = handles[1]
    config_handle.push_gc_time.assert_called_once_with(0, 0)
    config_handle.push_walltime.assert_not_called()
    config_handle.push_frame.assert_called_once_with("gc.config", "gc", 0, 0)


def test_lock_held_skips_the_count_instead_of_waiting() -> None:
    """With the lock held, as on same-thread reentry, the count is skipped, not the collection or the pause samples."""
    col: GCCollector = GCCollector()
    col._patch_active = True
    col._orig_collect = gc.collect
    col._explicit_count = 1
    assert col._lock.acquire(False)
    try:
        # Skipping the count must not skip the collection.
        collected: int = col._patched_collect()
        assert isinstance(collected, int)
        handles: list[mock.MagicMock] = _snapshot_handles(col, _window((1, 0, 0), (1000, 0, 0)))
        assert col._explicit_count == 1
    finally:
        col._lock.release()

    assert len(handles) == 2
    handles[0].push_gc_time.assert_called_once_with(1000, 1)
    handles[1].push_gc_time.assert_called_once_with(0, 0)
    # The count the busy lock kept goes out with the next snapshot.
    _snapshot_handles(col, _window())[-1].push_gc_time.assert_called_once_with(0, 1)
    assert col._explicit_count == 0


def test_restart_rewraps_after_app_restores_orig_collect() -> None:
    """If the app restores pre-profiler gc.collect before stop(), restart must wrap again.

    stop() only clears _installed_collect when it is still the current callable. Leaving that
    handle set while gc.collect is back to _orig_collect must not make the next start skip
    installation and leave explicit calls uncounted.
    """
    orig: Callable[..., int] = gc.collect
    col: GCCollector = GCCollector()
    col.start()
    try:
        first_wrapper: Callable[..., int] = col._installed_collect  # type: ignore[assignment]
        assert gc.collect is first_wrapper
        # Application undoes the patch while a later wrapper is gone — same as restoring the
        # saved pre-profiler collect before stop can unwrap.
        gc.collect = orig
        col.stop()
        assert col._installed_collect is first_wrapper
        assert gc.collect is orig
        col.start()
        assert col._installed_collect is not None
        assert col._installed_collect is not first_wrapper
        assert gc.collect is col._installed_collect
        gc.collect()
        assert col._explicit_count == 1
    finally:
        col.stop()
        gc.collect = orig


def test_patch_active_set_before_collect_replacement() -> None:
    """_patch_active must be True before gc.collect is published on first start."""
    orig: Callable[..., int] = gc.collect
    col: GCCollector = GCCollector()
    active_at_publish: list[bool] = []

    class _CollectModule:
        """Proxy so assigning gc.collect records _patch_active at publish time."""

        def __getattr__(self, name: str) -> object:
            return getattr(gc, name)

        def __setattr__(self, name: str, value: object) -> None:
            if name == "collect":
                active_at_publish.append(getattr(col, "_patch_active", False))
            setattr(gc, name, value)

    try:
        with mock.patch.object(gc_collector, "gc", _CollectModule()):
            col.start()
        assert active_at_publish == [True]
        assert col._patch_active is True
        assert gc.collect is col._installed_collect
    finally:
        col.stop()
        gc.collect = orig


def test_snapshot_gc_time_equals_total_pause_ns() -> None:
    """Emitted gc-time must be the window sum, and gc-samples the pause count."""
    total_ns: int = 1_000_000
    pause_count: int = 5

    handles: list[mock.MagicMock] = _snapshot_handles(GCCollector(), _window((0, 0, pause_count), (0, 0, total_ns)))

    pause_handle: mock.MagicMock = handles[0]
    gc_time_calls: list[tuple[int, int]] = [c.args for c in pause_handle.push_gc_time.call_args_list]
    assert gc_time_calls == [(total_ns, 1), (0, pause_count - 1)]
    pause_handle.push_frame.assert_called_once_with("gc.collect[gen=2]", "gc", 0, 2)
    pause_handle.push_walltime.assert_not_called()


def test_snapshot_emits_nothing_while_another_drains() -> None:
    # drain() returns None during another drain(), and those pauses wait for the next snapshot, as does the count.
    col: GCCollector = GCCollector()
    col._explicit_count = 2
    assert _snapshot_handles(col, None) == []
    assert col._explicit_count == 2


# ddup's sample-type mask is process-wide and frozen on the first start(), so an
# in-process run after other profiling tests never sees gc-time.
@pytest.mark.subprocess(
    env=dict(DD_PROFILING_OUTPUT_PPROF="/tmp/test_gc_pause_samples_appear_in_profile"),
    err=None,
)
def test_gc_pause_samples_appear_in_profile() -> None:
    import gc
    import os

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector.gc import GCCollector
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.pprof_utils import pprof_pb2

    pprof_prefix: str = os.environ["DD_PROFILING_OUTPUT_PPROF"]
    output_filename: str = pprof_prefix + "." + str(os.getpid())
    assert ddup.is_available
    ddup.config(
        env="test",
        service="test_gc_pause_samples_appear_in_profile",
        version="1.0",
        output_filename=pprof_prefix,
    )
    ddup.config_sample_type(ddup.SAMPLE_TYPE_GC)
    ddup.start()

    col: GCCollector = GCCollector()
    col.start()
    try:
        # Force a few collections to guarantee at least one gc.callbacks event
        gc.collect(0)
        gc.collect(1)
        gc.collect(2)
        col.snapshot()
    finally:
        col.stop()

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    sample_types: list[str] = [profile.string_table[sample_type.type] for sample_type in profile.sample_type]
    assert "gc-time" in sample_types, sample_types
    gc_time_samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "gc-time")

    # At least one sample must have a gc.collect frame
    gc_samples: list[pprof_pb2.Sample] = [
        s
        for s in gc_time_samples
        if any(
            "gc.collect" in pprof_utils.get_location_from_id(profile, loc_id).function_name for loc_id in s.location_id
        )
    ]
    assert len(gc_samples) > 0, "Expected at least one gc.collect gc-time sample"
    wall_time_samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "wall-time")
    assert not any(
        any(
            "gc.collect" in pprof_utils.get_location_from_id(profile, loc_id).function_name
            for loc_id in sample.location_id
        )
        for sample in wall_time_samples
    )


def test_gc_flag_keeps_profiler_positional_parameter_order() -> None:
    import inspect

    from ddtrace.profiling import profiler

    # Profiler(*args, **kwargs) forwards positionally, so a parameter inserted
    # before existing ones would rebind callers that pass arguments by position.
    existing: list[str] = [
        "service",
        "tags",
        "env",
        "version",
        "tracer",
        "api_key",
        "_memory_collector_enabled",
        "_stack_collector_enabled",
        "_lock_collector_enabled",
        "_pytorch_collector_enabled",
        "_exception_profiling_enabled",
        "enable_code_provenance",
        "endpoint_collection_enabled",
    ]
    params: list[str] = list(inspect.signature(profiler._ProfilerInstance.__init__).parameters)[1:]
    assert params[: len(existing)] == existing
    assert "_gc_collector_enabled" in params[len(existing) :]


@pytest.mark.subprocess()
def test_default_gc_collector_not_installed() -> None:
    from ddtrace.profiling import profiler
    from ddtrace.profiling.collector import gc as gc_collector

    assert all(not isinstance(col, gc_collector.GCCollector) for col in profiler.Profiler()._profiler._collectors)


@pytest.mark.subprocess(env=dict(DD_PROFILING_GC_TIME_ENABLED="true"))
def test_enable_gc_collector_via_env() -> None:
    from ddtrace.profiling import profiler
    from ddtrace.profiling.collector import gc as gc_collector

    assert any(isinstance(col, gc_collector.GCCollector) for col in profiler.Profiler()._profiler._collectors)


def test_rejected_gc_sample_types_clear_tag_and_settings() -> None:
    """Rejected GC columns must not leave profiler_config advertising gctime while settings say off."""
    import json

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.settings.profiling import config as profiling_config
    from ddtrace.profiling import profiler
    from ddtrace.profiling.collector import gc as gc_mod

    settings_payloads: list[str] = []

    def _capture_settings(payload: str) -> None:
        settings_payloads.append(payload)

    with (
        mock.patch.object(profiling_config.gc_time, "enabled", True),
        mock.patch.object(ddup, "config_sample_type", return_value=False) as mock_add_type,
        mock.patch.object(ddup, "config") as mock_config,
        mock.patch.object(ddup, "start"),
        mock.patch.object(ddup, "set_profiler_settings_json", side_effect=_capture_settings),
    ):
        inst: profiler._ProfilerInstance = profiler._ProfilerInstance(
            _gc_collector_enabled=True,
            endpoint_collection_enabled=False,
            _stack_collector_enabled=False,
            _lock_collector_enabled=False,
            _memory_collector_enabled=False,
            _exception_profiling_enabled=False,
        )
        assert any(isinstance(col, gc_mod.GCCollector) for col in inst._collectors)
        inst._start_exporter()

    mock_add_type.assert_called_once_with(ddup.SAMPLE_TYPE_GC)
    assert mock_config.call_count == 2  # provisional tag, then rewrite without gctime
    assert inst._gc_collector_enabled is False
    assert all(not isinstance(col, gc_mod.GCCollector) for col in inst._collectors)
    assert "gctime" not in str(inst.tags.get("profiler_config", "")).split("_")
    assert settings_payloads, "expected set_profiler_settings_json"
    settings: dict[str, Any] = json.loads(settings_payloads[0])["profiler"]["settings"]
    assert settings["gc_time.enabled"] is False


def test_suppressed_gc_still_reserves_sample_types() -> None:
    """Env GC opt-in must reserve schema columns even when this instance suppresses the collector."""
    import json

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.settings.profiling import config as profiling_config
    from ddtrace.profiling import profiler
    from ddtrace.profiling.collector import gc as gc_mod

    settings_payloads: list[str] = []

    def _capture_settings(payload: str) -> None:
        settings_payloads.append(payload)

    with (
        mock.patch.object(profiling_config.gc_time, "enabled", True),
        mock.patch.object(ddup, "config_sample_type", return_value=True) as mock_add_type,
        mock.patch.object(ddup, "config"),
        mock.patch.object(ddup, "start"),
        mock.patch.object(ddup, "set_profiler_settings_json", side_effect=_capture_settings),
    ):
        inst: profiler._ProfilerInstance = profiler._ProfilerInstance(
            _gc_collector_enabled=False,
            endpoint_collection_enabled=False,
            _stack_collector_enabled=False,
            _lock_collector_enabled=False,
            _memory_collector_enabled=False,
            _exception_profiling_enabled=False,
        )
        assert all(not isinstance(col, gc_mod.GCCollector) for col in inst._collectors)
        inst._start_exporter()

    mock_add_type.assert_called_once_with(ddup.SAMPLE_TYPE_GC)
    assert "gctime" not in str(inst.tags.get("profiler_config", "")).split("_")
    assert settings_payloads, "expected set_profiler_settings_json"
    settings: dict[str, Any] = json.loads(settings_payloads[0])["profiler"]["settings"]
    assert settings["gc_time.enabled"] is False


@pytest.mark.subprocess(err=None)
def test_profiler_starts_without_gc_collector_where_the_extension_is_missing() -> None:
    # The profiler imports the collector everywhere, and _gc_pause only builds where ddup does.
    import sys

    sys.modules["ddtrace.internal.datadog.profiling.gc_pause._gc_pause"] = None  # type: ignore[assignment]

    import pytest

    from ddtrace.internal.datadog.profiling import gc_pause
    from ddtrace.profiling import collector
    from ddtrace.profiling.collector.gc import GCCollector
    from ddtrace.profiling.profiler import Profiler

    assert not gc_pause.is_available
    col: GCCollector = GCCollector()
    with pytest.raises(collector.CollectorUnavailable):
        col.start()
    col._rollback_start()
    col.snapshot()

    prof: Profiler = Profiler(
        _gc_collector_enabled=True,
        _stack_collector_enabled=False,
        _lock_collector_enabled=False,
        _memory_collector_enabled=False,
        _exception_profiling_enabled=False,
    )
    prof.start()
    try:
        assert not any(isinstance(c, GCCollector) for c in prof._profiler._collectors)
    finally:
        prof.stop(flush=False)


def test_rollback_after_failed_first_start_restores_gc_collect() -> None:
    """A first start that fails after wrapping gc.collect must still unwrap it on rollback."""
    orig: Callable[..., int] = gc.collect
    col: GCCollector = GCCollector()
    try:
        with mock.patch.object(gc_pause, "start", side_effect=RuntimeError("start failed")):
            with pytest.raises(RuntimeError):
                col.start()
        col._rollback_start()
        assert gc.collect is orig
    finally:
        gc.collect = orig


def test_rollback_after_failed_start_keeps_other_monitor_reference() -> None:
    """A failed start and its rollback leave the runtime metrics GC monitor and its gc.callbacks entry alone."""
    orig: Callable[..., int] = gc.collect
    monitor: GCPauseMonitor = gc_pause_monitor()
    monitor.acquire()
    col: GCCollector = GCCollector()
    try:
        with mock.patch.object(gc_pause, "start", side_effect=RuntimeError("start failed")):
            with pytest.raises(RuntimeError):
                col.start()
        col._rollback_start()
        assert monitor._refcount == 1
        assert monitor._gc_hook in gc.callbacks
        assert _pause_callbacks() == []
        assert gc.collect is orig
    finally:
        monitor.release()
        gc.collect = orig


def test_lock_is_created_once_and_reset_in_place_after_fork() -> None:
    """The lock is plain, because every gc.collect() call takes it, and a restart keeps it.

    A forked child resets it from a wrapper hook, which runs before the regular after-fork hooks.
    """
    col: GCCollector = GCCollector()
    lock: Any = col._lock
    assert not isinstance(lock, forksafe.ResetObject)
    for _ in range(2):
        col.start()
        col.stop()
    assert col._lock is lock
    assert gc_collector._reset_after_fork in forksafe._registry_child_wrappers
    assert lock.acquire(False)
    reset: Iterator[None] = gc_collector._reset_after_fork()
    next(reset)
    assert col._lock is lock
    assert not lock.locked()
    with pytest.raises(StopIteration):
        next(reset)


def test_wrapped_gc_collect_still_pickles_by_reference() -> None:
    """Applications pickle gc.collect (multiprocessing pool.apply(gc.collect), dask client.run(gc.collect)).

    A bound method of the collector pickles the collector, and its lock cannot be pickled.
    """
    orig: Callable[..., int] = gc.collect
    col: GCCollector = GCCollector()
    col.start()
    try:
        assert gc.collect is not orig
        assert pickle.loads(pickle.dumps(gc.collect)) is gc.collect
    finally:
        col.stop()
    assert gc.collect is orig


def test_restart_during_patched_collect_does_not_raise_into_the_caller() -> None:
    """Profiler.stop(); Profiler.start() reuses its collectors.

    An application thread inside gc.collect() between the counter's acquire and release
    must release the lock it took, so a restart on another thread must not replace it.
    """
    col: GCCollector = GCCollector()
    lock: Any = col._lock
    col.start()

    class RestartAfterAcquire:
        """The lock the application thread took; another thread restarts the collector right then."""

        def acquire(self, blocking: bool = True) -> bool:
            acquired: bool = lock.acquire(blocking)
            col.stop()
            col.start()
            return acquired

        def release(self) -> None:
            lock.release()

    col._lock = RestartAfterAcquire()  # type: ignore[assignment]
    try:
        assert isinstance(gc.collect(), int)
        assert not lock.locked()
    finally:
        col.stop()
        col._lock = lock


def test_patched_collect_forwards_the_caller_arguments() -> None:
    """The wrapper passes on exactly what the caller gave, so an earlier gc.collect wrapper keeps working."""
    orig: Callable[..., int] = gc.collect
    seen: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def app_collect(*args: object, **kwargs: object) -> int:
        seen.append((args, kwargs))
        return orig(*args, **kwargs)

    gc.collect = app_collect
    col: GCCollector = GCCollector()
    col.start()
    try:
        gc.collect()
        gc.collect(generation=0)
        assert seen == [((), {}), ((), {"generation": 0})]
        assert col._explicit_count == 2
    finally:
        col.stop()
        gc.collect = orig


@pytest.mark.subprocess(err=None)
def test_real_fork_resets_gc_state_in_the_child_only() -> None:
    # Fork for real with a collection in flight while another thread holds the collector's lock. The child must reset
    # both, keep counting collections and explicit calls, and not hang on that lock; the parent keeps its own counts.
    import gc
    import os
    import signal
    import threading
    import time
    import traceback

    from ddtrace.internal.datadog.profiling.gc_pause import _gc_pause
    from ddtrace.profiling.collector.gc import GCCollector

    # Only explicit collections, so both sides of the fork can compare exact counts.
    gc.disable()
    col: GCCollector = GCCollector()
    col.start()
    gc.collect()
    gc.collect(0)
    # Stands in for a collection another thread had started when the process forked.
    next(cb for cb in gc.callbacks if getattr(cb, "__name__", None) == "_ddtrace_gc_pause_callback")(
        "start", {"generation": 1}
    )
    parent: dict[str, int] = _gc_pause._state()
    assert parent["starts_in_flight"] == 1
    assert (parent["pause_count_0"], parent["pause_count_1"], parent["pause_count_2"]) == (1, 0, 1)
    assert col._explicit_count == 2

    lock_held: threading.Event = threading.Event()
    release_lock: threading.Event = threading.Event()

    def hold_lock() -> None:
        with col._lock:
            lock_held.set()
            release_lock.wait()

    holder: threading.Thread = threading.Thread(target=hold_lock)
    holder.start()
    assert lock_held.wait(10)

    pid: int = os.fork()
    if pid == 0:
        exit_code: int = 1
        try:
            child: dict[str, int] = _gc_pause._state()
            assert child["installed"] == 1
            assert child["starts_in_flight"] == 0
            assert (child["pause_count_0"], child["pause_count_1"], child["pause_count_2"]) == (0, 0, 0)
            assert col._explicit_count == 0
            gc.collect(0)
            assert _gc_pause._state()["pause_count_0"] == 1
            assert col._explicit_count == 1
            exit_code = 0
        except BaseException:
            os.write(2, traceback.format_exc().encode())
        finally:
            os._exit(exit_code)

    release_lock.set()
    holder.join()
    status: int = -1
    for _ in range(600):
        waited: tuple[int, int] = os.waitpid(pid, os.WNOHANG)
        if waited[0] == pid:
            status = waited[1]
            break
        time.sleep(0.05)
    else:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        raise AssertionError("the forked child hung")
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, status

    try:
        assert _gc_pause._state() == parent
        assert col._explicit_count == 2
        gc.collect(0)
        assert col._explicit_count == 3
    finally:
        col.stop()


# A fresh process for the same reason as test_gc_pause_samples_appear_in_profile: ddup fixes its sample types on
# the first start().
@pytest.mark.subprocess(
    env=dict(DD_PROFILING_OUTPUT_PPROF="/tmp/test_gc_exported_counts_and_durations"),
    err=None,
)
def test_gc_exported_counts_and_durations() -> None:
    # Check the exported values, not only that gc-time samples exist: one generation's pauses export as one sample
    # carrying their count (gc-samples) and summed duration (gc-time), and the explicit gc.collect() count rides on
    # the gc.config sample, whose gc-time is zero.
    import gc
    import os

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling.gc_pause import _gc_pause
    from ddtrace.profiling.collector.gc import GCCollector
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.pprof_utils import pprof_pb2

    pprof_prefix: str = os.environ["DD_PROFILING_OUTPUT_PPROF"]
    output_filename: str = pprof_prefix + "." + str(os.getpid())
    ddup.config(
        env="test", service="test_gc_exported_counts_and_durations", version="1.0", output_filename=pprof_prefix
    )
    ddup.config_sample_type(ddup.SAMPLE_TYPE_GC)
    ddup.start()

    # Only explicit collections, so the window holds exactly the pauses below.
    gc.disable()
    col: GCCollector = GCCollector()
    col.start()
    try:
        for _ in range(3):
            gc.collect(0)
        # The window that snapshot() drains next.
        state: dict[str, int] = _gc_pause._state()
        explicit_calls: int = col._explicit_count
        col.snapshot()
    finally:
        col.stop()
    ddup.upload()

    assert explicit_calls == 3
    assert state["pause_count_0"] == 3
    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    gc_time: int = pprof_utils.get_sample_type_index(profile, "gc-time")
    gc_samples: int = pprof_utils.get_sample_type_index(profile, "gc-samples")

    gen0: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_function(profile, profile.sample, "gc.collect[gen=0]")
    assert len(gen0) == 1, gen0
    assert gen0[0].value[gc_samples] == state["pause_count_0"]
    assert gen0[0].value[gc_time] == state["pause_total_ns_0"]

    config: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_function(profile, profile.sample, "gc.config")
    assert len(config) == 1, config
    assert config[0].value[gc_samples] == explicit_calls
    assert config[0].value[gc_time] == 0

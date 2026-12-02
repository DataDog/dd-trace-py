"""Tests for the GC observability collector.

The native tracker it reads has its own tests in test_gc_pause.py, and its Python-free core in
ddtrace/internal/datadog/profiling/stack/test/test_gc_pause_core.cpp: the event cap, lock
contention, and a fork while another thread holds the lock.
"""

from __future__ import annotations

import gc
import pickle
import threading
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
from ddtrace.internal.settings.profiling import ProfilingConfig
from ddtrace.internal.settings.profiling import config as profiling_config
import ddtrace.profiling.collector.gc as gc_collector
from ddtrace.profiling.collector.gc import GCCollector
from tests.profiling.collector.gc_utils import busy_cyclic_collection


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


def test_start_installs_and_stop_removes_hooks() -> None:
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
    assert _pause_callbacks() == []
    assert _gc_pause._state()["installed"] == 0
    assert gc.collect is orig
    # A restart reuses the callback instead of adding a second one.
    col.start()
    try:
        assert _pause_callbacks() == callbacks
    finally:
        col.stop()
    assert _pause_callbacks() == []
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
    # Pauses at or above the event threshold leave the window totals, so put it out of reach.
    col: GCCollector = GCCollector(pause_event_threshold_ms=float("inf"))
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
        config_handle.push_gctime.assert_called_once_with(0, 2)
        config_handle.flush_sample.assert_called_once()
        assert col._explicit_count == 0
    finally:
        col.stop()


def _window(
    pause_count: tuple[int, int, int] = (0, 0, 0),
    pause_total_ns: tuple[int, int, int] = (0, 0, 0),
    events: tuple[tuple[int, int, int, int, int], ...] = (),
    dropped_pauses: int = 0,
    dropped_pause_ns: int = 0,
) -> gc_pause.Window:
    return _gc_pause.Window((pause_count, pause_total_ns, events, dropped_pauses, dropped_pause_ns, 0))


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


def _pause_handles(handles: list[mock.MagicMock]) -> list[mock.MagicMock]:
    return [h for h in handles if h.push_frame.call_args[0][0] != "gc.config"]


def _config_handle(handles: list[mock.MagicMock]) -> mock.MagicMock:
    config_handles: list[mock.MagicMock] = [h for h in handles if h.push_frame.call_args[0][0] == "gc.config"]
    assert len(config_handles) == 1
    return config_handles[0]


def test_drained_pause_records_pause_gctime() -> None:
    # Sub-threshold pauses stay in the per-generation window totals.
    handles: list[mock.MagicMock] = _snapshot_handles(GCCollector(), _window((1, 0, 0), (1000, 0, 0)))

    assert len(handles) == 2
    pause_handle: mock.MagicMock = handles[0]
    pause_handle.push_gctime.assert_called_once_with(1000, 1)
    pause_handle.push_walltime.assert_not_called()
    pause_handle.push_frame.assert_called_once_with("gc.collect[gen=0]", "gc", 0, 0)
    pause_handle.push_gc_event.assert_not_called()
    pause_handle.push_threadinfo.assert_not_called()
    pause_handle.flush_sample.assert_called_once()
    pause_handle.push_alloc.assert_not_called()
    config_handle: mock.MagicMock = handles[1]
    config_handle.push_gctime.assert_called_once_with(0, 0)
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
    handles[0].push_gctime.assert_called_once_with(1000, 1)
    handles[1].push_gctime.assert_called_once_with(0, 0)
    # The count the busy lock kept goes out with the next snapshot.
    _snapshot_handles(col, _window())[-1].push_gctime.assert_called_once_with(0, 1)
    assert col._explicit_count == 0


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


def test_snapshot_gctime_equals_total_pause_ns() -> None:
    """Emitted gc-time must be the window sum, and gc-samples the pause count."""
    total_ns: int = 1_000_000
    pause_count: int = 5

    handles: list[mock.MagicMock] = _snapshot_handles(GCCollector(), _window((0, 0, pause_count), (0, 0, total_ns)))

    pause_handle: mock.MagicMock = handles[0]
    gctime_calls: list[tuple[int, int]] = [c.args for c in pause_handle.push_gctime.call_args_list]
    assert gctime_calls == [(total_ns, 1), (0, pause_count - 1)]
    pause_handle.push_frame.assert_called_once_with("gc.collect[gen=2]", "gc", 0, 2)
    pause_handle.push_walltime.assert_not_called()


def test_snapshot_emits_nothing_while_another_drains() -> None:
    # drain() returns None during another drain(), and those pauses wait for the next snapshot, as does the count.
    col: GCCollector = GCCollector()
    col._explicit_count = 2
    assert _snapshot_handles(col, None) == []
    assert col._explicit_count == 2


def test_long_pause_emitted_as_timestamped_event() -> None:
    thread_id: int = threading.get_ident()
    native_id: int = threading.get_native_id()
    window: gc_pause.Window = _window(
        (0, 0, 1), (0, 0, 100), events=((2, 5_000_000, 123_456_789, thread_id, native_id),)
    )

    pause_handles: list[mock.MagicMock] = _pause_handles(_snapshot_handles(GCCollector(), window))

    events: list[mock.MagicMock] = [h for h in pause_handles if h.push_gc_event.called]
    buckets: list[mock.MagicMock] = [h for h in pause_handles if not h.push_gc_event.called]
    assert len(events) == 1
    assert len(buckets) == 1
    events[0].push_gctime.assert_called_once_with(5_000_000, 1)
    events[0].push_frame.assert_called_once_with("gc.collect[gen=2]", "gc", 0, 2)
    events[0].push_gc_generation.assert_called_once_with(2)
    events[0].push_gc_event.assert_called_once_with(gc_collector._GC_EVENT_PAUSE)
    # The end time the tracker recorded, not the time of the flush.
    events[0].push_monotonic_ns.assert_called_once_with(123_456_789)
    threadinfo: tuple[int, int, str] = events[0].push_threadinfo.call_args[0]
    assert threadinfo[:2] == (thread_id, native_id)
    assert threadinfo[2]
    buckets[0].push_gctime.assert_called_once_with(100, 1)
    buckets[0].push_gc_event.assert_not_called()
    buckets[0].push_threadinfo.assert_not_called()
    assert sum(h.push_gctime.call_args_list[0].args[0] for h in pause_handles) == 5_000_100


def test_dropped_pauses_counted_on_config_sample_per_window() -> None:
    # Two events; past the cap, a 3 ms and a 4 ms pause went to the totals, next to a 0.5 ms one below the threshold.
    events: tuple[tuple[int, int, int, int, int], ...] = ((0, 2_000_000, 1, 1, 1), (0, 2_000_000, 2, 1, 1))
    window: gc_pause.Window = _window(
        (2, 1, 0), (3_500_000, 4_000_000, 0), events=events, dropped_pauses=2, dropped_pause_ns=7_000_000
    )

    handles: list[mock.MagicMock] = _snapshot_handles(GCCollector(), window)

    config: mock.MagicMock = _config_handle(handles)
    config.push_gc_dropped_pauses.assert_called_once_with(2)
    config.push_gc_dropped_pause_ns.assert_called_once_with(7_000_000)
    # Labels only: the dropped pauses are already in the totals.
    config.push_gctime.assert_called_once_with(0, 0)
    # Kept events plus window totals cover every pause exactly once.
    pause_handles: list[mock.MagicMock] = _pause_handles(handles)
    assert sum(h.push_gctime.call_args_list[0].args[0] for h in pause_handles) == 2 * 2_000_000 + 7_500_000
    assert sum(c.args[1] for h in pause_handles for c in h.push_gctime.call_args_list) == 5

    next_config: mock.MagicMock = _config_handle(_snapshot_handles(GCCollector(), _window()))
    next_config.push_gc_dropped_pauses.assert_not_called()
    next_config.push_gc_dropped_pause_ns.assert_not_called()


def test_pause_event_keeps_native_id_after_thread_exits(gc_disabled: None) -> None:
    col: GCCollector = GCCollector(pause_event_threshold_ms=0.0)
    col.start()
    try:
        worker: threading.Thread = threading.Thread(target=gc.collect, args=(0,))
        worker.start()
        worker.join()
        handles: list[mock.MagicMock] = _snapshot_handles(col, _gc_pause.drain())
    finally:
        col.stop()

    events: list[mock.MagicMock] = [h for h in _pause_handles(handles) if h.push_gc_event.called]
    assert len(events) == 1
    threadinfo: tuple[int, int, str] = events[0].push_threadinfo.call_args[0]
    assert threadinfo[:2] == (worker.ident, worker.native_id)


def test_pause_event_thread_id_ignores_later_get_ident_patch(gc_disabled: None) -> None:
    col: GCCollector = GCCollector(pause_event_threshold_ms=0.0)
    os_thread_id: int = threading.get_ident()
    col.start()
    try:
        # gevent's monkey patching can replace _thread.get_ident with greenlet ids after ddtrace is imported.
        with (
            mock.patch("_thread.get_ident", return_value=os_thread_id + 1),
            mock.patch("threading.get_ident", return_value=os_thread_id + 1),
        ):
            gc.collect(0)
            handles: list[mock.MagicMock] = _snapshot_handles(col, _gc_pause.drain())
    finally:
        col.stop()

    events: list[mock.MagicMock] = [h for h in _pause_handles(handles) if h.push_gc_event.called]
    assert len(events) == 1
    assert events[0].push_threadinfo.call_args[0][0] == os_thread_id


def test_overlapping_snapshots_emit_each_pause_once(gc_disabled: None) -> None:
    col: GCCollector = GCCollector(pause_event_threshold_ms=0.0)
    handles: list[mock.MagicMock] = []

    def make_handle() -> mock.MagicMock:
        handle: mock.MagicMock = mock.MagicMock()
        handles.append(handle)
        if len(handles) == 1:
            # A second flush runs while the first is still emitting its samples.
            gc.collect(1)
            col.snapshot()
        return handle

    col.start()
    try:
        gc.collect(2)
        with mock.patch.object(gc_collector, "ddup") as mock_ddup:
            mock_ddup.SampleHandle.side_effect = make_handle
            col.snapshot()
    finally:
        col.stop()

    events: list[mock.MagicMock] = [h for h in handles if h.push_gc_event.called]
    assert sorted(h.push_gc_generation.call_args[0][0] for h in events) == [1, 2]


def test_pause_event_threshold_from_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DD_PROFILING_GC_TIME_PAUSE_EVENT_THRESHOLD_MS", raising=False)
    assert ProfilingConfig().gc_time.pause_event_threshold_ms == 1.0
    monkeypatch.setenv("DD_PROFILING_GC_TIME_PAUSE_EVENT_THRESHOLD_MS", "2.5")
    assert ProfilingConfig().gc_time.pause_event_threshold_ms == 2.5
    monkeypatch.setattr(profiling_config.gc_time, "pause_event_threshold_ms", 2.5)
    col: GCCollector = GCCollector()
    assert col._event_threshold_ns == 2_500_000
    col.start()
    try:
        assert _gc_pause._state()["threshold_ns"] == 2_500_000
    finally:
        col.stop()


def test_infinite_pause_event_threshold_keeps_every_pause_in_the_totals(
    monkeypatch: pytest.MonkeyPatch, gc_disabled: None
) -> None:
    monkeypatch.setenv("DD_PROFILING_GC_TIME_PAUSE_EVENT_THRESHOLD_MS", "inf")
    threshold_ms: float = ProfilingConfig().gc_time.pause_event_threshold_ms
    assert threshold_ms == float("inf")
    col: GCCollector = GCCollector(pause_event_threshold_ms=threshold_ms)
    assert col._event_threshold_ns is None
    col.start()
    try:
        assert _gc_pause._state()["threshold_ns"] == -1
        # Long enough for an event at the default threshold.
        busy_cyclic_collection(0.02)
        state: dict[str, int] = _gc_pause._state()
    finally:
        col.stop()

    assert state["event_count"] == 0
    assert state["pause_count_2"] == 1
    assert state["pause_total_ns_2"] >= 1_000_000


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


@pytest.mark.subprocess(
    env=dict(DD_PROFILING_OUTPUT_PPROF="/tmp/test_gc_pause_labels_in_profile"),
    err=None,
)
def test_gc_pause_labels_in_profile() -> None:
    import gc
    import os
    import time

    # The body runs as a script, which evaluates annotations, so it needs its own import.
    from typing import Optional  # noqa: F401

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector.gc import GCCollector
    from tests.profiling.collector import pprof_utils
    from tests.profiling.collector.pprof_utils import pprof_pb2

    pprof_prefix: str = os.environ["DD_PROFILING_OUTPUT_PPROF"]
    output_filename: str = pprof_prefix + "." + str(os.getpid())
    assert ddup.is_available
    ddup.config(
        env="test",
        service="test_gc_pause_labels_in_profile",
        version="1.0",
        output_filename=pprof_prefix,
        timeline_enabled=True,
    )
    ddup.config_sample_type(ddup.SAMPLE_TYPE_GC)
    ddup.start()

    slack_ns: int = 20_000_000
    # Only the collections below, and every pause is long enough for an event of its own.
    gc.disable()
    col: GCCollector = GCCollector(pause_event_threshold_ms=0.0)
    before_ns: int = time.time_ns()
    col.start()
    try:
        # One generation 2 pause, then generation 0 pauses to five past the cap of 1,024 events.
        gc.collect(2)
        for _ in range(1_024 + 4):
            gc.collect(0)
        after_ns: int = time.time_ns()
        # Keep the flush well after the pauses, so a sample stamped at flush time falls outside them.
        time.sleep(0.1)
        col.snapshot()
    finally:
        col.stop()

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    event_generations: set[int] = set()
    for sample in profile.sample:
        event: Optional[pprof_pb2.Label] = pprof_utils.get_label_with_key(profile.string_table, sample, "gc event")
        if event is None:
            continue
        assert profile.string_table[event.str] == "pause", sample
        generation: Optional[pprof_pb2.Label] = pprof_utils.get_label_with_key(
            profile.string_table, sample, "gc generation"
        )
        assert generation is not None, sample
        event_generations.add(generation.num)
        end: Optional[pprof_pb2.Label] = pprof_utils.get_label_with_key(
            profile.string_table, sample, "end_timestamp_ns"
        )
        assert end is not None, sample
        assert before_ns - slack_ns <= end.num <= after_ns + slack_ns, (before_ns, end.num, after_ns)
    # A zero numeric label must still be exported.
    assert {0, 2} <= event_generations, event_generations

    config_samples: list[pprof_pb2.Sample] = [
        s
        for s in profile.sample
        if any(
            pprof_utils.get_location_from_id(profile, loc_id).function_name == "gc.config" for loc_id in s.location_id
        )
    ]
    assert len(config_samples) == 1, config_samples
    dropped: Optional[pprof_pb2.Label] = pprof_utils.get_label_with_key(
        profile.string_table, config_samples[0], "gc dropped pauses"
    )
    dropped_ns: Optional[pprof_pb2.Label] = pprof_utils.get_label_with_key(
        profile.string_table, config_samples[0], "gc dropped pause ns"
    )
    assert dropped is not None and dropped.num >= 5, config_samples[0]
    assert dropped_ns is not None and dropped_ns.num > 0, config_samples[0]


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
    # Pauses at or above the event threshold leave the window totals, so put it out of reach.
    col: GCCollector = GCCollector(pause_event_threshold_ms=float("inf"))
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

    # Only explicit collections, so the window holds exactly the pauses below, and none of them becomes an event.
    gc.disable()
    col: GCCollector = GCCollector(pause_event_threshold_ms=float("inf"))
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

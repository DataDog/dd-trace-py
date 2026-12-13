import json
import sys
import threading
import time
from unittest import mock

import pytest

from ddtrace.internal.datadog.profiling import ddup
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE
from ddtrace.profiling import profiler
from ddtrace.profiling.telemetry import emit_profiler_telemetry


_NS = TELEMETRY_NAMESPACE.PROFILER


@pytest.fixture(autouse=True)
def _reset_profiler():
    yield
    profiler.Profiler._active_instance = None
    profiler.Profiler._exit_signal_handler = None


@pytest.mark.skipif(not ddup.is_available, reason="ddup native extension not available")
class TestProfilerTelemetryEndToEnd:
    """Start a real profiler, let it flush, and verify telemetry metrics are emitted."""

    def test_flush_emits_stack_sampler_metrics(self):
        """A single manual flush after the profiler has been running should emit stack sampler gauges."""
        with mock.patch("ddtrace.profiling.telemetry.telemetry_writer") as mock_tw:
            p = profiler.Profiler()
            p.start()
            try:
                # Let the stack sampler run briefly so it accumulates stats.
                time.sleep(0.2)

                # Trigger one manual flush (snapshot + collect stats + upload + telemetry).
                p._profiler._scheduler.flush()
            finally:
                p.stop(flush=False)

        count_calls = {c.args[1]: c.args[2] for c in mock_tw.add_count_metric.call_args_list}

        # Always-present counts from the native ProfilerStats.
        assert "stack.capture_cpu_time_us" in count_calls
        assert "stack.sample_count" in count_calls
        assert "stack.sampling_event_count" in count_calls

        # sample_count should be > 0 after the sampler ran.
        assert count_calls["stack.sample_count"] > 0

    def test_flush_emits_flush_wall_time(self):
        with mock.patch("ddtrace.profiling.telemetry.telemetry_writer") as mock_tw:
            p = profiler.Profiler()
            p.start()
            try:
                p._profiler._scheduler.flush()
            finally:
                p.stop(flush=False)

        dist_calls = {c.args[1]: c.args[2] for c in mock_tw.add_distribution_metric.call_args_list}
        assert "flush.wall_time_ms" in dist_calls
        assert dist_calls["flush.wall_time_ms"] > 0

    def test_all_metrics_use_profiler_namespace(self):
        with mock.patch("ddtrace.profiling.telemetry.telemetry_writer") as mock_tw:
            p = profiler.Profiler()
            p.start()
            try:
                time.sleep(0.1)
                p._profiler._scheduler.flush()
            finally:
                p.stop(flush=False)

        for call in mock_tw.add_gauge_metric.call_args_list:
            assert call.args[0] is _NS
        for call in mock_tw.add_distribution_metric.call_args_list:
            assert call.args[0] is _NS


@pytest.mark.skipif(not ddup.is_available, reason="ddup native extension not available")
class TestLockTelemetryEndToEnd:
    """Start a real profiler with lock profiling, exercise locks, and verify telemetry."""

    def test_flush_emits_lock_metrics_after_contention(self):
        with mock.patch("ddtrace.profiling.telemetry.telemetry_writer") as mock_tw:
            # Use 100% capture rate so every lock event is sampled.
            from ddtrace.profiling.collector import CaptureSampler

            p = profiler.Profiler()
            p.start()
            try:
                # Override samplers on lock collectors so new locks use 100% capture.
                for col in p._profiler._collectors:
                    if hasattr(col, "_capture_sampler"):
                        col._capture_sampler = CaptureSampler(100.0)

                # Create lock AFTER sampler override so it gets the 100% sampler.
                lock = threading.Lock()
                for _ in range(10):
                    lock.acquire()
                    lock.release()

                p._profiler._scheduler.flush()
            finally:
                p.stop(flush=False)

        count_calls = {c.args[1]: c.args[2] for c in mock_tw.add_count_metric.call_args_list}
        assert "lock.events_sampled" in count_calls
        assert count_calls["lock.events_sampled"] > 0

        gauge_calls = {c.args[1]: c.args[2] for c in mock_tw.add_gauge_metric.call_args_list}
        assert "lock.avg_acquire_overhead_ns" in gauge_calls
        assert gauge_calls["lock.avg_acquire_overhead_ns"] >= 0


@pytest.mark.skipif(not ddup.is_available, reason="ddup native extension not available")
@pytest.mark.skipif(not hasattr(sys, "monitoring"), reason="sys.monitoring requires Python 3.12+")
class TestExceptionTelemetryEndToEnd:
    """Start a real profiler, raise exceptions, and verify telemetry."""

    def test_flush_emits_exception_metrics(self, monkeypatch):
        from ddtrace.internal.settings.profiling import config as profiling_config

        # Set sampling_interval to 1 so every exception is sampled, avoiding
        # flakiness from the default interval of 100 with a random first gap.
        monkeypatch.setattr(profiling_config.exception, "sampling_interval", 1)

        with mock.patch("ddtrace.profiling.telemetry.telemetry_writer") as mock_tw:
            p = profiler.Profiler(_exception_profiling_enabled=True)
            p.start()
            try:
                for _ in range(10):
                    try:
                        raise ValueError("test")
                    except ValueError:
                        pass

                p._profiler._scheduler.flush()
            finally:
                p.stop(flush=False)

        count_calls = {c.args[1]: c.args[2] for c in mock_tw.add_count_metric.call_args_list}
        assert "exception.events_seen" in count_calls
        assert count_calls["exception.events_seen"] > 0
        assert "exception.events_sampled" in count_calls
        assert count_calls["exception.events_sampled"] > 0


@pytest.mark.skipif(not ddup.is_available, reason="ddup native extension not available")
class TestMemallocTelemetryEndToEnd:
    """Start a real profiler with memory profiling, and verify snapshot timing is emitted."""

    def test_flush_emits_memalloc_snapshot_time(self):
        with mock.patch("ddtrace.profiling.telemetry.telemetry_writer") as mock_tw:
            p = profiler.Profiler(_memory_collector_enabled=True)
            p.start()
            try:
                # Allocate some objects so the heap has content to snapshot.
                _objects = [dict(x=i) for i in range(1000)]

                p._profiler._scheduler.flush()

                del _objects
            finally:
                p.stop(flush=False)

        dist_calls = {c.args[1]: c.args[2] for c in mock_tw.add_distribution_metric.call_args_list}
        assert "memalloc.snapshot_wall_time_ms" in dist_calls
        assert dist_calls["memalloc.snapshot_wall_time_ms"] >= 0


@pytest.mark.skipif(not ddup.is_available, reason="ddup native extension not available")
class TestUploadReturnsStats:
    """Verify ddup.upload() returns valid ProfilerStats JSON."""

    @pytest.fixture(autouse=True)
    def _init_ddup(self):
        ddup.config(env="test", service="test", version="0.0.0", tags={})
        ddup.start()

    def test_returns_valid_json(self):
        stats_json, _ = ddup.upload()
        stats = json.loads(stats_json)
        assert isinstance(stats, dict)

    def test_contains_required_keys(self):
        stats = json.loads(ddup.upload()[0])
        assert "sample_count" in stats
        assert "sampling_event_count" in stats
        assert "sample_capture_cpu_time_us" in stats

    def test_stats_reflect_pushed_sample(self):
        handle = ddup.SampleHandle()
        handle.push_walltime(1, 1)
        handle.flush_sample()

        stats = json.loads(ddup.upload()[0])
        assert isinstance(stats["sample_count"], int)
        assert isinstance(stats["sample_capture_cpu_time_us"], int)


@pytest.mark.skipif(not ddup.is_available, reason="ddup native extension not available")
class TestProfilerStatsTelemetrySync:
    """Verify that every ProfilerStats JSON key is covered by the telemetry mapping."""

    def test_all_stats_keys_are_mapped_or_skipped(self):
        """Every key in the native stats JSON must appear in _COUNTER_METRICS,
        _GAUGE_METRICS, or _SKIPPED_KEYS.  If this test fails, a new field was
        added to ProfilerStats without updating telemetry.py.
        """
        from ddtrace.profiling.telemetry import _COUNTER_METRICS
        from ddtrace.profiling.telemetry import _GAUGE_METRICS
        from ddtrace.profiling.telemetry import _SKIPPED_KEYS

        # Get a real stats JSON with all fields populated by running the sampler briefly.
        ddup.config(env="test", service="test", version="0.0.0", tags={})
        ddup.start()

        p = profiler.Profiler()
        p.start()
        try:
            time.sleep(0.2)
            p._profiler._scheduler.flush()
        finally:
            p.stop(flush=False)

        stats_json, _ = ddup.upload()
        assert stats_json, "upload returned empty stats JSON"
        stats = json.loads(stats_json)

        mapped_keys = {k for k, _ in _COUNTER_METRICS} | {k for k, _ in _GAUGE_METRICS}
        all_covered = mapped_keys | _SKIPPED_KEYS

        unmapped = set(stats.keys()) - all_covered
        assert not unmapped, (
            f"ProfilerStats JSON keys not covered in telemetry.py: {unmapped}. "
            "Add them to _COUNTER_METRICS, _GAUGE_METRICS, or _SKIPPED_KEYS."
        )


@mock.patch("ddtrace.profiling.telemetry.telemetry_writer")
class TestEmitProfilerTelemetryEdgeCases:
    """Unit tests for edge cases that don't need native extensions."""

    def test_empty_stats_json_only_emits_flush_times(self, mock_tw):
        emit_profiler_telemetry(2_000_000, 1_000_000, 1_000_000, "")

        dist_calls = {c.args[1] for c in mock_tw.add_distribution_metric.call_args_list}
        assert "flush.wall_time_ms" in dist_calls
        assert "flush.snapshot_wall_time_ms" in dist_calls
        assert "flush.upload_wall_time_ms" in dist_calls
        # No stats-derived gauges should be emitted when stats_json is empty.
        gauge_names = {c.args[1] for c in mock_tw.add_gauge_metric.call_args_list}
        assert "stack.sampling_interval_us" not in gauge_names
        assert "memalloc.heap.tracker_size" not in gauge_names

    def test_invalid_json_does_not_raise(self, mock_tw):
        emit_profiler_telemetry(1_000_000, 500_000, 500_000, "not valid json{{{")

        dist_calls = {c.args[1] for c in mock_tw.add_distribution_metric.call_args_list}
        assert "flush.wall_time_ms" in dist_calls
        # No stats-derived gauges should be emitted when JSON is invalid.
        gauge_names = {c.args[1] for c in mock_tw.add_gauge_metric.call_args_list}
        assert "stack.sampling_interval_us" not in gauge_names
        assert "memalloc.heap.tracker_size" not in gauge_names

    def test_optional_fields_omitted_when_absent(self, mock_tw):
        minimal_stats = json.dumps(
            {
                "sample_count": 5,
                "sampling_event_count": 1,
                "sample_capture_cpu_time_us": 100,
            }
        )
        emit_profiler_telemetry(1_000_000, 500_000, 500_000, minimal_stats)

        gauge_names = {c.args[1] for c in mock_tw.add_gauge_metric.call_args_list}
        assert "stack.sampling_interval_us" not in gauge_names
        assert "stack.string_table_count" not in gauge_names
        assert "memalloc.heap.tracker_size" not in gauge_names

    def test_upload_failure_reason_is_counted(self, mock_tw):
        emit_profiler_telemetry(1_000_000, 500_000, 500_000, "", upload_failure_reason="export")

        upload_failed = mock.call(_NS, "upload_failed", 1, (("reason", "export"),))
        assert mock_tw.add_count_metric.call_args_list.count(upload_failed) == 1

    def test_successful_upload_is_not_counted_as_failed(self, mock_tw):
        emit_profiler_telemetry(1_000_000, 500_000, 500_000, "")

        assert "upload_failed" not in {c.args[1] for c in mock_tw.add_count_metric.call_args_list}

    def test_stats_json_emits_frame_truncation_metrics(self, mock_tw) -> None:
        """Named depth_buckets in upload stats_json drive frames.* telemetry alone."""
        stats_json: str = json.dumps(
            {
                "frame_truncation": {
                    "alloc": {
                        "max_frames": 64,
                        "samples": 10,
                        "samples_truncated": 4,
                        "frames_dropped": 144,
                        "max_depth": 100,
                        "depth_buckets": {"le_64": 6, "le_128": 4, "le_256": 0, "le_599": 0, "gt_599": 0},
                    },
                },
                "memalloc_walk_ns": 5000,
            }
        )
        emit_profiler_telemetry(1_000_000, 500_000, 500_000, stats_json)

        tags: tuple[tuple[str, str], ...] = (("collector", "alloc"), ("max_frames", "64"))
        frame_count_calls = [
            call for call in mock_tw.add_count_metric.call_args_list if call.args[1].startswith("frames.")
        ]
        assert frame_count_calls == [
            mock.call(_NS, "frames.samples", 10, tags),
            mock.call(_NS, "frames.samples_truncated", 4, tags),
            mock.call(_NS, "frames.stack_depth", 6, tags + (("depth", "le_64"),)),
            mock.call(_NS, "frames.stack_depth", 4, tags + (("depth", "le_128"),)),
        ]
        # Flush timings are always emitted; frame depth / walk follow.
        assert mock.call(_NS, "frames.max_depth", 100, tags) in mock_tw.add_distribution_metric.call_args_list
        assert (
            mock.call(_NS, "memalloc.walk_ns", 5000, (("max_frames", "64"),))
            in mock_tw.add_distribution_metric.call_args_list
        )

    def test_missing_frame_truncation_skips_truncation_metrics(self, mock_tw) -> None:
        emit_profiler_telemetry(1_000_000, 500_000, 500_000, json.dumps({"sample_count": 1}))

        metric_names: set[str] = {c.args[1] for c in mock_tw.add_count_metric.call_args_list} | {
            c.args[1] for c in mock_tw.add_distribution_metric.call_args_list
        }
        assert "frames.samples" not in metric_names
        assert "frames.max_depth" not in metric_names
        assert "memalloc.walk_ns" not in metric_names


@pytest.mark.skipif(not ddup.is_available, reason="ddup native extension not available")
@pytest.mark.subprocess(out="ok", err=None)
def test_fork_resets_telemetry_counters() -> None:
    """After fork, Cython telemetry counters must be zero so the child
    does not re-report the parent's pending events.
    """
    import os
    import threading

    from ddtrace.profiling import profiler
    from ddtrace.profiling.collector import CaptureSampler

    p = profiler.Profiler()
    p.start()

    # Override samplers to 100% so every lock event is captured.
    for col in p._profiler._collectors:
        if hasattr(col, "_capture_sampler"):
            col._capture_sampler = CaptureSampler(100.0)

    # Generate lock and exception events in the parent.
    lock = threading.Lock()
    for _ in range(20):
        lock.acquire()
        lock.release()
    for _ in range(50):
        try:
            raise ValueError("parent exception")
        except ValueError:
            pass

    pid = os.fork()
    if pid == 0:
        # Child: forksafe hooks should have zeroed the parent's counters.
        # The parent accumulated 20+ lock events and 50+ exception events.
        # If the hooks ran, the child sees at most a few stray events from
        # internal exceptions during fork setup
        from ddtrace.profiling.collector._exception import _get_and_reset_exception_telemetry
        from ddtrace.profiling.collector._lock import _get_and_reset_lock_telemetry
        from ddtrace.profiling.collector.memalloc import _get_and_reset_memalloc_telemetry

        lock_events, _, _ = _get_and_reset_lock_telemetry()
        exc_seen, _ = _get_and_reset_exception_telemetry()
        memalloc_ns = _get_and_reset_memalloc_telemetry()

        # Parent had 20+ lock events; child must have far fewer.
        if lock_events > 5:
            os._exit(1)
        # Parent had 50+ exception events seen; child must have far fewer.
        if exc_seen > 5:
            os._exit(2)
        if memalloc_ns != 0:
            os._exit(3)

        print("ok", end="")
        os._exit(0)
    else:
        _, status = os.waitpid(pid, 0)
        p.stop(flush=False)
        assert os.WIFEXITED(status), f"child did not exit cleanly: {status}"
        assert os.WEXITSTATUS(status) == 0, (
            f"child exit code {os.WEXITSTATUS(status)}: "
            "1=lock counters nonzero, 2=exception counters nonzero, 3=memalloc counter nonzero"
        )

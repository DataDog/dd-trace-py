"""Profiler overhead telemetry.

Emits internal telemetry metrics about profiler overhead, called once per
flush cycle from the scheduler.
"""

import json
from typing import Any
from typing import Optional

from ddtrace.internal.logger import get_logger
from ddtrace.internal.telemetry import telemetry_writer
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE


LOG = get_logger(__name__)

_NS = TELEMETRY_NAMESPACE.PROFILER

# ---------------------------------------------------------------------------
# Native ProfilerStats → telemetry mapping
#
# Each entry maps a JSON key from get_internal_metadata_json() to a telemetry
# metric name and type.  To emit a new ProfilerStats field, add one row here.
# The JSON key comes from the C++ counter_info / gauge_info / flag_info tables
# in profiler_stats.hpp; keep the two in sync.
# ---------------------------------------------------------------------------

# (json_key, telemetry_name, emit_function)
# "count" metrics accumulate over the period and reset on swap.
# "gauge" metrics are point-in-time snapshots (last value wins).
_COUNTER_METRICS: list[tuple[str, str]] = [
    ("copy_memory_error_count", "stack.copy_memory_error_count"),
    ("gc_gc_stats_time_us", "gc.gc_stats_time_us"),
    ("gc_get_objects_time_us", "gc.get_objects_time_us"),
    ("gc_name_resolve_time_us", "gc.name_resolve_time_us"),
    ("gc_serialize_time_us", "gc.serialize_time_us"),
    ("gc_snapshot_count", "gc.snapshot_count"),
    ("gc_snapshot_truncated_count", "gc.snapshot_truncated_count"),
    ("gc_snapshot_wall_time_us", "gc.snapshot_wall_time_us"),
    ("gc_survivor_update_time_us", "gc.survivor_update_time_us"),
    ("gc_type_scan_time_us", "gc.type_scan_time_us"),
    ("intern_failed_count", "stack.intern_failed_count"),
    ("interpreter_walk_cycle_count", "stack.interpreter_walk_cycle_count"),
    ("interpreter_walk_limit_count", "stack.interpreter_walk_limit_count"),
    ("interpreter_walk_uninitialised_count", "stack.interpreter_walk_uninitialised_count"),
    ("sample_capture_cpu_time_us", "stack.capture_cpu_time_us"),
    ("sample_count", "stack.sample_count"),
    ("sampling_event_count", "stack.sampling_event_count"),
]

_GAUGE_METRICS: list[tuple[str, str]] = [
    ("asyncio_task_count", "stack.asyncio_task_count"),
    ("gc_edge_count", "gc.edge_count"),
    ("gc_object_count", "gc.object_count"),
    ("greenlet_count", "stack.greenlet_count"),
    ("heap_tracker_cap_drops", "memalloc.heap.cap_drops"),
    ("heap_tracker_count", "memalloc.heap.tracker_size"),
    ("heap_tracker_failed_drops", "memalloc.heap.failed_drops"),
    ("sampling_interval_us", "stack.sampling_interval_us"),
    ("string_table_count", "stack.string_table_count"),
]

# JSON keys from ProfilerStats that are intentionally not emitted as telemetry metrics.
# Flags are boolean diagnostics, not numeric overhead metrics.
# serialize_failed_count is a backend-only diagnostic.
# asyncio offsets are internal implementation details.
# frame_truncation / memalloc_walk_ns are emitted specially below (tagged metrics).
_SKIPPED_KEYS: frozenset[str] = frozenset(
    {
        # Flags (boolean diagnostics)
        "asyncio_initialized",
        "asyncio_loop_tracked",
        "asyncio_runtime_offsets_discovered",
        "fast_copy_memory_capable",
        "fast_copy_memory_desired",
        "fast_copy_memory_enabled",
        "fast_copy_memory_syscall_fallback",
        "fast_copy_memory_user_disabled",
        # Internal offsets
        "asyncio_interpreter_tasks_head_offset",
        "asyncio_thread_tasks_head_offset",
        # Backend-only diagnostic
        "serialize_failed_count",
        # Tagged metrics: see _emit_frame_truncation()
        "frame_truncation",
        "memalloc_walk_ns",
    }
)


def emit_profiler_telemetry(
    flush_wall_time_ns: int,
    snapshot_wall_time_ns: int,
    upload_wall_time_ns: int,
    stats_json: str,
    upload_failure_reason: Optional[str] = None,
) -> None:
    """Parse native ProfilerStats and emit telemetry metrics.

    Called from the scheduler after each flush.

    :param flush_wall_time_ns: Total wall-clock duration of the flush in nanoseconds.
    :param snapshot_wall_time_ns: Wall-clock duration of the snapshot phase in nanoseconds.
    :param upload_wall_time_ns: Wall-clock duration of the upload phase in nanoseconds.
    :param stats_json: JSON string returned by ``ddup.upload()``, captured at
        the swap boundary so it reflects the exact completed period. Frame
        truncation (``frame_truncation`` / ``memalloc_walk_ns``) is included.
    :param upload_failure_reason: Failure reason returned by ``ddup.upload()``, or None if
        no profile was dropped.
    """
    telemetry_writer.add_distribution_metric(_NS, "flush.wall_time_ms", flush_wall_time_ns / 1e6)
    telemetry_writer.add_distribution_metric(_NS, "flush.snapshot_wall_time_ms", snapshot_wall_time_ns / 1e6)
    telemetry_writer.add_distribution_metric(_NS, "flush.upload_wall_time_ms", upload_wall_time_ns / 1e6)

    if upload_failure_reason is not None:
        telemetry_writer.add_count_metric(_NS, "upload_failed", 1, (("reason", upload_failure_reason),))

    if stats_json:
        try:
            stats: dict[str, Any] = json.loads(stats_json)
        except (json.JSONDecodeError, TypeError):
            LOG.debug("[profiling] Failed to parse profiler stats JSON: %s", stats_json, exc_info=True)
        else:
            _emit_native_stats(stats)
            _emit_frame_truncation(stats)

    _emit_lock_metrics()
    _emit_exception_metrics()
    _emit_memalloc_metrics()


def _emit_frame_truncation(stats: dict[str, Any]) -> None:
    """Emit per-collector stack truncation counts from ProfilerStats JSON."""
    frame_truncation: Any = stats.get("frame_truncation")
    if not isinstance(frame_truncation, dict):
        return

    for collector, collector_stats in frame_truncation.items():
        if not isinstance(collector_stats, dict):
            continue
        max_frames: Any = collector_stats.get("max_frames")
        samples: Any = collector_stats.get("samples")
        samples_truncated: Any = collector_stats.get("samples_truncated")
        max_depth: Any = collector_stats.get("max_depth")
        depth_buckets: Any = collector_stats.get("depth_buckets")
        if not isinstance(samples, int) or not isinstance(samples_truncated, int):
            continue
        if not isinstance(max_frames, int) or not isinstance(max_depth, int):
            continue
        if not isinstance(depth_buckets, dict):
            continue

        tags: tuple[tuple[str, str], ...] = (("collector", str(collector)), ("max_frames", str(max_frames)))
        telemetry_writer.add_count_metric(_NS, "frames.samples", samples, tags)
        telemetry_writer.add_count_metric(_NS, "frames.samples_truncated", samples_truncated, tags)
        # frames_dropped stays in profile metadata; intake registers
        # frames.samples_truncated, not a frames.dropped metric.
        telemetry_writer.add_distribution_metric(_NS, "frames.max_depth", max_depth, tags)
        for bucket, count in depth_buckets.items():
            if isinstance(count, int) and count:
                telemetry_writer.add_count_metric(_NS, "frames.stack_depth", count, tags + (("depth", str(bucket)),))

    walk_ns: Any = stats.get("memalloc_walk_ns", 0)
    if isinstance(walk_ns, int) and walk_ns and "alloc" in frame_truncation:
        alloc_stats: Any = frame_truncation["alloc"]
        if isinstance(alloc_stats, dict) and isinstance(alloc_stats.get("max_frames"), int):
            memalloc_tags: tuple[tuple[str, str], ...] = (("max_frames", str(alloc_stats["max_frames"])),)
            telemetry_writer.add_distribution_metric(_NS, "memalloc.walk_ns", walk_ns, memalloc_tags)


def _emit_native_stats(stats: dict[str, Any]) -> None:
    """Emit all native ProfilerStats fields as telemetry metrics."""
    for json_key, metric_name in _COUNTER_METRICS:
        value = stats.get(json_key)
        if value is not None:
            telemetry_writer.add_count_metric(_NS, metric_name, value)

    for json_key, metric_name in _GAUGE_METRICS:
        value = stats.get(json_key)
        if value is not None:
            telemetry_writer.add_gauge_metric(_NS, metric_name, value)


def _emit_lock_metrics() -> None:
    """Emit lock profiler overhead metrics."""
    try:
        from ddtrace.profiling.collector._lock import _get_and_reset_lock_telemetry
    except ImportError:
        return

    events_sampled, overhead_total_ns, overhead_count = _get_and_reset_lock_telemetry()

    if events_sampled > 0:
        telemetry_writer.add_count_metric(_NS, "lock.events_sampled", events_sampled)

    if overhead_count > 0:
        avg_overhead_ns = overhead_total_ns / overhead_count
        telemetry_writer.add_gauge_metric(_NS, "lock.avg_acquire_overhead_ns", avg_overhead_ns)


def _emit_exception_metrics() -> None:
    """Emit exception profiler overhead metrics."""
    try:
        from ddtrace.profiling.collector._exception import _get_and_reset_exception_telemetry
    except ImportError:
        return

    events_seen, events_sampled = _get_and_reset_exception_telemetry()

    if events_seen > 0:
        telemetry_writer.add_count_metric(_NS, "exception.events_seen", events_seen)

    if events_sampled > 0:
        telemetry_writer.add_count_metric(_NS, "exception.events_sampled", events_sampled)


def discard_pending_telemetry() -> None:
    """Discard all pending collector telemetry counters without emitting.

    Called when the profiler stops without flushing, so the next profiler
    instance does not inherit stale counts.
    """
    try:
        from ddtrace.profiling.collector._lock import _get_and_reset_lock_telemetry

        _get_and_reset_lock_telemetry()
    except ImportError:
        pass
    try:
        from ddtrace.profiling.collector._exception import _get_and_reset_exception_telemetry

        _get_and_reset_exception_telemetry()
    except ImportError:
        pass
    try:
        from ddtrace.profiling.collector.memalloc import _get_and_reset_memalloc_telemetry

        _get_and_reset_memalloc_telemetry()
    except ImportError:
        pass


def _emit_memalloc_metrics() -> None:
    """Emit memory allocation profiler overhead metrics."""
    try:
        from ddtrace.profiling.collector.memalloc import _get_and_reset_memalloc_telemetry
    except ImportError:
        return

    snapshot_ns = _get_and_reset_memalloc_telemetry()

    if snapshot_ns > 0:
        telemetry_writer.add_distribution_metric(_NS, "memalloc.snapshot_wall_time_ms", snapshot_ns / 1e6)

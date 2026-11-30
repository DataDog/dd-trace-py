"""Profiler overhead telemetry.

Emits internal telemetry metrics about profiler overhead, called once per
flush cycle from the scheduler.
"""

import json
from typing import Any

from ddtrace.internal.logger import get_logger
from ddtrace.internal.telemetry import telemetry_writer
from ddtrace.internal.telemetry.constants import TELEMETRY_NAMESPACE


LOG = get_logger(__name__)

_NS = TELEMETRY_NAMESPACE.PROFILER


def emit_profiler_telemetry(
    flush_wall_time_ns: int,
    snapshot_wall_time_ns: int,
    upload_wall_time_ns: int,
    stats_json: str,
) -> None:
    """Parse native ProfilerStats and emit telemetry metrics.

    Called from the scheduler after each flush.

    :param flush_wall_time_ns: Total wall-clock duration of the flush in nanoseconds.
    :param snapshot_wall_time_ns: Wall-clock duration of the snapshot phase in nanoseconds.
    :param upload_wall_time_ns: Wall-clock duration of the upload phase in nanoseconds.
    :param stats_json: JSON string from ``ddup.collect_stats_json()``, collected before the
        upload swaps and resets the native stats.
    """
    telemetry_writer.add_distribution_metric(_NS, "flush.wall_time_ms", flush_wall_time_ns / 1e6)
    telemetry_writer.add_distribution_metric(_NS, "flush.snapshot_wall_time_ms", snapshot_wall_time_ns / 1e6)
    telemetry_writer.add_distribution_metric(_NS, "flush.upload_wall_time_ms", upload_wall_time_ns / 1e6)

    if stats_json:
        try:
            stats = json.loads(stats_json)
        except (json.JSONDecodeError, TypeError):
            LOG.debug("[profiling] Failed to parse profiler stats JSON: %s", stats_json, exc_info=True)
        else:
            _emit_stack_sampler_metrics(stats)
            _emit_memory_metrics(stats)

    _emit_lock_metrics()
    _emit_exception_metrics()
    _emit_memalloc_metrics()


def _emit_stack_sampler_metrics(stats: dict[str, Any]) -> None:
    """Emit metrics from the native stack sampler."""
    # CPU time spent by the sampler thread capturing samples (microseconds)
    cpu_time_us = stats.get("sample_capture_cpu_time_us")
    if cpu_time_us is not None:
        telemetry_writer.add_count_metric(_NS, "stack.capture_cpu_time_us", cpu_time_us)

    sample_count = stats.get("sample_count")
    if sample_count is not None:
        telemetry_writer.add_count_metric(_NS, "stack.sample_count", sample_count)

    sampling_event_count = stats.get("sampling_event_count")
    if sampling_event_count is not None:
        telemetry_writer.add_count_metric(_NS, "stack.sampling_event_count", sampling_event_count)

    sampling_interval_us = stats.get("sampling_interval_us")
    if sampling_interval_us is not None:
        telemetry_writer.add_gauge_metric(_NS, "stack.sampling_interval_us", sampling_interval_us)

    string_table_count = stats.get("string_table_count")
    if string_table_count is not None:
        telemetry_writer.add_gauge_metric(_NS, "stack.string_table_count", string_table_count)

    asyncio_task_count = stats.get("asyncio_task_count")
    if asyncio_task_count is not None:
        telemetry_writer.add_gauge_metric(_NS, "stack.asyncio_task_count", asyncio_task_count)

    greenlet_count = stats.get("greenlet_count")
    if greenlet_count is not None:
        telemetry_writer.add_gauge_metric(_NS, "stack.greenlet_count", greenlet_count)


def _emit_memory_metrics(stats: dict[str, Any]) -> None:
    """Emit heap tracker metrics."""
    heap_tracker_size = stats.get("heap_tracker_count")
    if heap_tracker_size is not None:
        telemetry_writer.add_gauge_metric(_NS, "memalloc.heap.tracker_size", heap_tracker_size)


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


def _emit_memalloc_metrics() -> None:
    """Emit memory allocation profiler overhead metrics."""
    try:
        from ddtrace.profiling.collector.memalloc import _get_and_reset_memalloc_telemetry
    except ImportError:
        return

    snapshot_ns = _get_and_reset_memalloc_telemetry()

    if snapshot_ns > 0:
        telemetry_writer.add_distribution_metric(_NS, "memalloc.snapshot_wall_time_ms", snapshot_ns / 1e6)

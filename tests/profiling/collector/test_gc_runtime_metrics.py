"""The profiler's GC collector must leave the runtime metrics GC monitor alone.

The collector and its own tests live in datadog-profiling. The monitor belongs to the tracer, so
the checks that use both stay here.
"""

from __future__ import annotations

import gc
from typing import Any
from typing import Iterator
from unittest import mock

import pytest

from ddtrace.internal.datadog.profiling.gc_pause import _gc_pause
from ddtrace.internal.runtime.gc_monitor import GCPauseMonitor
from ddtrace.internal.runtime.gc_monitor import gc_pause_monitor
import ddtrace.profiling.collector.gc as gc_collector
from ddtrace.profiling.collector.gc import GCCollector


def _pause_callbacks() -> list[Any]:
    return [cb for cb in gc.callbacks if getattr(cb, "__name__", None) == "_ddtrace_gc_pause_callback"]


@pytest.fixture(autouse=True)
def _isolate_pause_tracker() -> Iterator[None]:
    """Clear the sticky GC pause callback between tests: stop() leaves it registered but inert."""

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


def test_start_adds_no_runtime_metrics_monitor_hook() -> None:
    monitor: GCPauseMonitor = gc_pause_monitor()
    col: GCCollector = GCCollector()
    col.start()
    try:
        assert len(_pause_callbacks()) == 1
        assert monitor._gc_hook not in gc.callbacks
        assert not any(isinstance(getattr(cb, "__self__", None), GCCollector) for cb in gc.callbacks)
    finally:
        col.stop()


def test_rollback_after_failed_start_keeps_other_monitor_reference() -> None:
    """A failed start and its rollback leave the runtime metrics GC monitor and its gc.callbacks entry alone."""
    monitor: GCPauseMonitor = gc_pause_monitor()
    monitor.acquire()
    col: GCCollector = GCCollector()
    try:
        with mock.patch.object(gc_collector.gc_pause, "start", side_effect=RuntimeError("start failed")):
            with pytest.raises(RuntimeError):
                col.start()
        col._rollback_start()
        assert monitor._refcount == 1
        assert monitor._gc_hook in gc.callbacks
        assert _pause_callbacks() == []
    finally:
        monitor.release()

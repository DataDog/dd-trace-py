"""The legacy profiler import paths resolve to the datadog-profiling modules."""

import importlib
import pickle
import sys
import threading

import pytest


_ALIASES = [
    ("ddtrace.internal.settings.profiling", "_datadog_profiling.settings"),
    ("ddtrace.profiling._asyncio", "_datadog_profiling._asyncio"),
    ("ddtrace.profiling._faulthandler", "_datadog_profiling._faulthandler"),
    ("ddtrace.profiling._threading", "_datadog_profiling._threading"),
    ("ddtrace.profiling.scheduler", "_datadog_profiling.scheduler"),
    ("ddtrace.profiling.telemetry", "_datadog_profiling.telemetry"),
    ("ddtrace.profiling.collector", "_datadog_profiling.collector"),
    ("ddtrace.profiling.collector._exception", "_datadog_profiling.collector._exception"),
    ("ddtrace.profiling.collector._fast_sampling", "_datadog_profiling.collector._fast_sampling"),
    ("ddtrace.profiling.collector._lock", "_datadog_profiling.collector._lock"),
    ("ddtrace.profiling.collector._sampler", "_datadog_profiling.collector._sampler"),
    ("ddtrace.profiling.collector._task", "_datadog_profiling.collector._task"),
    ("ddtrace.profiling.collector.asyncio", "_datadog_profiling.collector.asyncio"),
    ("ddtrace.profiling.collector.exception", "_datadog_profiling.collector.exception"),
    ("ddtrace.profiling.collector.gc", "_datadog_profiling.collector.gc"),
    ("ddtrace.profiling.collector.memalloc", "_datadog_profiling.collector.memalloc"),
    ("ddtrace.profiling.collector.stack", "_datadog_profiling.collector.stack"),
    ("ddtrace.profiling.collector.threading", "_datadog_profiling.collector.threading"),
    ("ddtrace.profiling.collector._memalloc", "_ddtrace_native.profiling.collector._memalloc"),
    ("ddtrace.internal.datadog.profiling._types", "_datadog_profiling.internal._types"),
    ("ddtrace.internal.datadog.profiling.native_call_monitor", "_datadog_profiling.internal.native_call_monitor"),
    ("ddtrace.internal.datadog.profiling.util", "_datadog_profiling.internal.util"),
    ("ddtrace.internal.datadog.profiling.ddup", "_datadog_profiling.internal.ddup"),
    ("ddtrace.internal.datadog.profiling.stack", "_datadog_profiling.internal.stack"),
]


@pytest.mark.parametrize("legacy,shared", _ALIASES)
def test_legacy_path_is_the_shared_module(legacy, shared, monkeypatch):
    module = importlib.import_module(legacy)
    assert module is importlib.import_module(shared)
    assert sys.modules[legacy] is module
    monkeypatch.setattr(module, "_bridge_identity_probe", object(), raising=False)
    assert sys.modules[shared]._bridge_identity_probe is module._bridge_identity_probe


@pytest.mark.subprocess()
def test_legacy_submodule_imported_first_is_not_loaded_twice():
    import sys

    from ddtrace.profiling.collector import _lock

    assert _lock is sys.modules["_datadog_profiling.collector._lock"]
    assert _lock.__spec__.name == "_datadog_profiling.collector._lock"

    from _datadog_profiling.collector import _lock as shared

    assert shared is _lock


def test_lock_pickled_by_an_older_ddtrace_unpickles():
    # Older releases pickled locks with the reducer under its ddtrace module path.
    payload = b"cddtrace.profiling.collector._lock\n_get_original_lock_class\n(Vthreading\nVLock\ntR."
    assert pickle.loads(payload) is threading.Lock


def test_profiler_is_the_datadog_profiling_profiler():
    from _datadog_profiling import profiler as shared

    from ddtrace.profiling import Profiler
    from ddtrace.profiling import profiler

    assert issubclass(Profiler, shared.Profiler)
    assert issubclass(profiler._ProfilerInstance, shared._ProfilerInstance)


def test_profiler_instance_takes_spans_from_the_tracer():
    import ddtrace
    from ddtrace.profiling import profiler

    instance = profiler._ProfilerInstance(_stack_collector_enabled=False, _memory_collector_enabled=False)
    assert instance.tracer is ddtrace.tracer
    clone = instance.copy()
    assert clone.tracer is ddtrace.tracer
    assert clone == instance


@pytest.mark.parametrize("enabled", (True, False))
def test_profiler_instance_forwards_the_gc_collector_argument(enabled):
    from _datadog_profiling.collector.gc import GCCollector

    from ddtrace.profiling import profiler

    instance = profiler._ProfilerInstance(
        _stack_collector_enabled=False, _memory_collector_enabled=False, _gc_collector_enabled=enabled
    )
    assert instance._gc_collector_enabled is enabled
    assert any(isinstance(c, GCCollector) for c in instance._collectors) is enabled

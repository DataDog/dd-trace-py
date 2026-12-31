"""The public collector and scheduler classes keep the constructors that take the tracer."""

import importlib
import threading

import pytest

import ddtrace
from ddtrace.internal.profiling import tracer_hooks
from ddtrace.profiling import scheduler
from ddtrace.profiling.collector import asyncio as asyncio_collector
from ddtrace.profiling.collector import stack
from ddtrace.profiling.collector import threading as threading_collector


_LEGACY_MODULES = [
    ("ddtrace.profiling.collector", "_datadog_profiling.collector"),
    ("ddtrace.profiling.collector.asyncio", "_datadog_profiling.collector.asyncio"),
    ("ddtrace.profiling.collector.stack", "_datadog_profiling.collector.stack"),
    ("ddtrace.profiling.collector.threading", "_datadog_profiling.collector.threading"),
    ("ddtrace.profiling.scheduler", "_datadog_profiling.scheduler"),
]

_THREADING_LOCK_COLLECTORS = [
    "ThreadingLockCollector",
    "ThreadingRLockCollector",
    "ThreadingSemaphoreCollector",
    "ThreadingBoundedSemaphoreCollector",
    "ThreadingConditionCollector",
]

_ASYNCIO_LOCK_COLLECTORS = [
    "AsyncioLockCollector",
    "AsyncioSemaphoreCollector",
    "AsyncioBoundedSemaphoreCollector",
    "AsyncioConditionCollector",
]

_LEGACY_CLASSES = (
    [("ddtrace.profiling.collector.stack", "_datadog_profiling.collector.stack", "StackCollector")]
    + [
        ("ddtrace.profiling.collector.threading", "_datadog_profiling.collector.threading", name)
        for name in _THREADING_LOCK_COLLECTORS
    ]
    + [
        ("ddtrace.profiling.collector.asyncio", "_datadog_profiling.collector.asyncio", name)
        for name in _ASYNCIO_LOCK_COLLECTORS
    ]
    + [
        ("ddtrace.profiling.scheduler", "_datadog_profiling.scheduler", name)
        for name in ("Scheduler", "ServerlessScheduler")
    ]
)


@pytest.mark.parametrize("legacy,shared", _LEGACY_MODULES)
def test_legacy_module_reads_the_shared_module(legacy, shared):
    legacy_module = importlib.import_module(legacy)
    shared_module = importlib.import_module(shared)
    public = [name for name in dir(shared_module) if not name.startswith("__")]
    assert public
    for name in public:
        # Submodules of the same name are the legacy modules.
        if f"{legacy}.{name}" not in dict(_LEGACY_MODULES):
            assert hasattr(legacy_module, name), name
    with pytest.raises(AttributeError):
        legacy_module.no_such_name


@pytest.mark.parametrize("legacy,shared,name", _LEGACY_CLASSES)
def test_legacy_class_stands_for_the_shared_class(legacy, shared, name):
    # The profiler creates the shared classes, so they pass isinstance checks against the legacy names.
    legacy_class = getattr(importlib.import_module(legacy), name)
    shared_class = getattr(importlib.import_module(shared), name)
    assert legacy_class is not shared_class
    assert issubclass(legacy_class, shared_class)
    assert issubclass(shared_class, legacy_class)
    assert not issubclass(object, legacy_class)
    assert not isinstance(object(), legacy_class)

    class UserSubclass(legacy_class):
        pass

    assert issubclass(UserSubclass, legacy_class)
    assert issubclass(UserSubclass, shared_class)
    assert not issubclass(shared_class, UserSubclass)


def test_legacy_submodule_attributes_are_the_legacy_modules():
    import ddtrace.profiling.collector as collector

    assert collector.stack is stack
    assert collector.threading is threading_collector
    assert collector.asyncio is asyncio_collector


def test_profiler_collectors_are_instances_of_the_legacy_classes():
    from _datadog_profiling.collector import threading as shared_threading

    from ddtrace.profiling import profiler

    instance = profiler._ProfilerInstance(_memory_collector_enabled=False)
    assert any(isinstance(c, stack.StackCollector) for c in instance._collectors)
    assert isinstance(instance._scheduler, scheduler.Scheduler)
    # The profiler creates the lock collectors when the application imports threading.
    shared = shared_threading.ThreadingLockCollector(module=threading)
    assert isinstance(shared, threading_collector.ThreadingLockCollector)
    assert not isinstance(shared, threading_collector.ThreadingRLockCollector)


@pytest.mark.parametrize("by_keyword", (True, False))
def test_stack_collector_links_the_spans_of_tracer(by_keyword, tracer, monkeypatch):
    collector = stack.StackCollector(tracer=tracer) if by_keyword else stack.StackCollector(None, tracer)
    assert collector.tracer is tracer
    assert collector.link_spans is not None

    linked = []
    monkeypatch.setattr(tracer_hooks.stack, "link_span", lambda *args: linked.append(args))
    unlink = collector.link_spans()
    try:
        with tracer.trace("test", span_type="web") as span:
            pass
    finally:
        unlink()
    assert (span.span_id, span.span_id, "web") in linked


def test_stack_collector_without_tracer_links_no_spans():
    collector = stack.StackCollector(tracer=None)
    assert collector.tracer is None
    assert collector.link_spans is None


def test_stack_collector_takes_link_spans():
    def link_spans():
        return lambda: None

    collector = stack.StackCollector(nframes=5, link_spans=link_spans)
    assert collector.nframes == 5
    assert collector.link_spans is link_spans
    with pytest.raises(TypeError):
        stack.StackCollector(tracer=ddtrace.tracer, link_spans=link_spans)


def _lock_collectors():
    for name in _THREADING_LOCK_COLLECTORS:
        yield getattr(threading_collector, name), {"module": threading}
    for name in _ASYNCIO_LOCK_COLLECTORS:
        yield getattr(asyncio_collector, name), {}


@pytest.mark.parametrize("collector_class,kwargs", list(_lock_collectors()))
def test_lock_collector_takes_the_tracer(collector_class, kwargs, tracer):
    by_keyword = collector_class(tracer=tracer, capture_pct=50, **kwargs)
    positional = collector_class(tracer, 50, **kwargs)
    for collector in (by_keyword, positional):
        # The tracer's bound method, which the collector calls for each sampled event.
        assert collector.current_span == tracer.current_span
        assert collector.tracer is tracer
        assert collector.capture_pct == 50

    without = collector_class(None, **kwargs)
    assert without.current_span is None
    assert without.tracer is None

    current_span = collector_class(current_span=tracer.current_span, **kwargs)
    assert current_span.current_span == tracer.current_span
    with pytest.raises(TypeError):
        collector_class(tracer, current_span=tracer.current_span, **kwargs)


@pytest.mark.parametrize("scheduler_class", (scheduler.Scheduler, scheduler.ServerlessScheduler))
def test_scheduler_takes_the_tracer(scheduler_class, tracer, monkeypatch):
    drained = []
    monkeypatch.setattr(
        tracer._endpoint_call_counter_span_processor, "reset", lambda: drained.append(tracer) or ({}, {})
    )
    monkeypatch.setattr(type(tracer), "agent_trace_url", property(lambda self: "http://tracer:8126"), raising=False)

    for instance in (scheduler_class(None, tracer), scheduler_class(tracer=tracer)):
        assert instance._agent_url() == "http://tracer:8126"
        assert instance._drain_endpoint_counts() == ({}, {})
    assert drained == [tracer, tracer]

    assert scheduler_class(None, tracer, 3.0).interval == 3.0


@pytest.mark.parametrize("tracer_args", ({}, {"tracer": None}))
def test_scheduler_uploads_with_the_global_tracer_by_default(tracer_args):
    # As on earlier releases: the tracer defaults to the global tracer, and uploads without one use it too.
    instance = scheduler.Scheduler(**tracer_args)
    assert instance._agent_url() == ddtrace.tracer.agent_trace_url


def test_scheduler_takes_upload_callables():
    def agent_url():
        return "http://custom:8126"

    def drain_endpoint_counts():
        return ({}, {})

    instance = scheduler.Scheduler(agent_url=agent_url, drain_endpoint_counts=drain_endpoint_counts)
    assert instance._agent_url is agent_url
    assert instance._drain_endpoint_counts is drain_endpoint_counts

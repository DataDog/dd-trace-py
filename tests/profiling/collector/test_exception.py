from contextlib import ExitStack
import os
from pathlib import Path
import sys
import time
from types import CodeType
from typing import TYPE_CHECKING

import pytest

from ddtrace.internal.datadog.profiling import ddup
from ddtrace.internal.profiling.tracer_hooks import link_spans
from ddtrace.profiling.collector import exception
from ddtrace.trace import Tracer
from tests.profiling.collector import pprof_utils
from tests.profiling.collector.test_utils import upload


if TYPE_CHECKING:
    from tests.profiling.collector import pprof_pb2

# Exception profiling requires Python 3.12
pytestmark = pytest.mark.skipif(sys.version_info < (3, 12), reason="Exception profiling requires Python 3.12+")


def _setup_profiler(tmp_path: Path, test_name: str) -> str:
    """Configure ddup and return the output filename for profile parsing."""
    pprof_prefix = str(tmp_path / test_name)
    output_filename = pprof_prefix + "." + str(os.getpid())
    assert ddup.is_available
    ddup.config(env="test", service=test_name, version="1.0", output_filename=pprof_prefix)
    ddup.start()
    return output_filename


# Helper functions to throw exceptions


def _deep_recursion(depth: int) -> None:
    if depth == 0:
        raise ValueError("deep error")
    return _deep_recursion(depth - 1)


@pytest.mark.subprocess(out=None, err=None)
def test_exception_monitoring_setup_failure_releases_registration():
    """A failed registration rolls the multiplexer back so a later start can succeed.

    On Python 3.15+ the asyncio monitoring hook registers with the shared
    multiplexer at import time, so the tool is only fully released when no
    ambient registration exists.
    """
    import sys

    import pytest

    from ddtrace.internal import monitoring
    from ddtrace.internal import service
    from ddtrace.profiling.collector import exception

    real_set_events = sys.monitoring.set_events
    # The subprocess harness runs the function body as module-level code, so a
    # mutable container replaces the nonlocal flag a closure would normally use.
    failed = [False]

    def fail_first_enable(tool_id: int, events: int) -> None:
        if events == sys.monitoring.events.RAISE and not failed[0]:
            failed[0] = True
            raise RuntimeError("set events failed")
        real_set_events(tool_id, events)

    sys.monitoring.set_events = fail_first_enable
    first = exception.ExceptionCollector(sampling_interval=1)

    with pytest.raises(RuntimeError, match="set events failed"):
        first.start()

    ambient = len(monitoring._registry)
    assert monitoring._global_raise_handler is None
    if not ambient:
        assert monitoring._tool_id is None
        assert sys.monitoring.get_tool(3) is None

    sys.monitoring.set_events = real_set_events
    second = exception.ExceptionCollector(sampling_interval=1)
    second.start()
    try:
        assert second.status == service.ServiceStatus.RUNNING
        tool_id = monitoring.get_tool_id()
        assert sys.monitoring.get_tool(tool_id) == "ddtrace"
        assert sys.monitoring.get_events(tool_id) & sys.monitoring.events.RAISE
    finally:
        second.stop()


@pytest.mark.subprocess(out=None, err=None)
def test_exception_stop_unregistration_failure_is_contained():
    """A failed unregister during stop must not wedge the collector.

    On Python 3.15+ the asyncio monitoring hook registers with the shared
    multiplexer at import time, so the tool is only fully released when no
    ambient registration exists.
    """
    from ddtrace.internal import monitoring
    from ddtrace.internal import service
    from ddtrace.profiling.collector import _exception as _exc
    from ddtrace.profiling.collector import exception

    def failing_unregister(handler: object) -> None:
        raise RuntimeError("unregister failed")

    real_unregister = monitoring.unregister_global
    monitoring.unregister_global = failing_unregister
    collector = exception.ExceptionCollector(sampling_interval=1)
    collector.start()

    collector.stop()
    assert collector.status == service.ServiceStatus.STOPPED
    assert monitoring._global_raise_handler is _exc._exception_handler

    monitoring.unregister_global = real_unregister
    monitoring.unregister_global(_exc._exception_handler)
    assert monitoring._global_raise_handler is None
    if not len(monitoring._registry):
        assert monitoring._tool_id is None


@pytest.mark.subprocess(out=None, err=None)
def test_exception_stop_releases_shared_tool_when_last_registration():
    """Stopping the last registration frees the shared tool and removes the RAISE callback.

    On Python 3.15+ the asyncio monitoring hook registers with the shared
    multiplexer at import time, so the tool is only fully released when no
    ambient registration exists.
    """
    import sys

    from ddtrace.internal import monitoring
    from ddtrace.internal import service
    from ddtrace.profiling.collector import exception

    ambient = len(monitoring._registry)
    collector = exception.ExceptionCollector(sampling_interval=1)
    collector.start()
    tool_id = monitoring.get_tool_id()

    collector.stop()
    assert collector.status == service.ServiceStatus.STOPPED
    assert monitoring._global_raise_handler is None
    assert not (sys.monitoring.get_events(tool_id) & sys.monitoring.events.RAISE)
    if ambient:
        assert monitoring._tool_id == tool_id
    else:
        assert monitoring._tool_id is None
        assert sys.monitoring.get_tool(tool_id) is None
        assert sys.monitoring.get_events(tool_id) == 0


@pytest.mark.parametrize("profiler_first", [False, True])
def test_exception_profiler_shares_tool_with_handled_exceptions(profiler_first: bool) -> None:
    """Profiler and handled-error startup order does not change global event ownership."""
    from ddtrace.internal import monitoring
    from ddtrace.profiling.collector._exception import _exception_handler

    class HandledExceptionHandler(monitoring.MonitoringEventHandler):
        def on_exception_handled(
            self, code: CodeType, instruction_offset: int, handled_exception: BaseException
        ) -> None:
            pass

    handled_handler = HandledExceptionHandler()
    collector = exception.ExceptionCollector(sampling_interval=100)

    with ExitStack() as stack:
        if profiler_first:
            stack.enter_context(collector)
            monitoring.register_global(handled_handler)
            stack.callback(monitoring.unregister_global, handled_handler)
        else:
            monitoring.register_global(handled_handler)
            stack.callback(monitoring.unregister_global, handled_handler)
            stack.enter_context(collector)

        tool_id = monitoring.get_tool_id()
        sys_monitoring = getattr(sys, "monitoring")
        events = sys_monitoring.get_events(tool_id)
        assert events & sys_monitoring.events.EXCEPTION_HANDLED
        assert events & sys_monitoring.events.RAISE
        assert monitoring._global_exception_handled_handler is handled_handler
        assert monitoring._global_raise_handler is _exception_handler
        # Direct delivery: CPython calls the profiler's guarded Cython callback,
        # while the wrapped EXCEPTION_HANDLED callback stays multiplexer-owned.
        assert (
            sys_monitoring.register_callback(tool_id, sys.monitoring.events.RAISE, _exception_handler.on_raise)
            is _exception_handler.on_raise
        )
        assert (
            sys_monitoring.register_callback(
                tool_id, sys_monitoring.events.EXCEPTION_HANDLED, monitoring._on_exception_handled
            )
            is monitoring._on_exception_handled
        )


# Pprof profile tests


def test_exception_with_tracer(tmp_path: Path, tracer: Tracer) -> None:
    """Test exception profiling captures samples during active tracer spans."""
    from ddtrace import ext
    from ddtrace.profiling.collector import stack

    output_filename = _setup_profiler(tmp_path, "test_exception_with_tracer")

    tracer._endpoint_call_counter_span_processor.enable()

    with exception.ExceptionCollector(sampling_interval=1):
        with stack.StackCollector(link_spans=link_spans(tracer)):
            with tracer.trace("foobar", resource="resource", span_type=ext.SpanTypes.WEB):
                for _ in range(10):
                    try:
                        raise ValueError("traced exception")
                    except ValueError:
                        pass
                time.sleep(0.5)

    upload(tracer)

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    assert len(samples) > 0

    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(
            exception_type="builtins\\.ValueError",
        ),
        print_samples_on_failure=True,
    )


# Callable type helpers for instrumentation coverage tests


class _CountingIterator:
    """Iterator that raises StopIteration after *n* items."""

    def __init__(self, n: int) -> None:
        self._remaining = n

    def __iter__(self) -> "_CountingIterator":
        return self

    def __next__(self) -> int:
        if self._remaining <= 0:
            raise StopIteration
        self._remaining -= 1
        return self._remaining

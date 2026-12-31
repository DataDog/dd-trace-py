import _thread
from contextlib import ExitStack
import inspect
import os
from pathlib import Path
import sys
import threading
import time
from types import CodeType
from typing import TYPE_CHECKING
from typing import Any
from typing import Callable
from typing import Iterator
from unittest import mock

import pytest

from ddtrace.internal.datadog.profiling import ddup
from ddtrace.profiling.collector import exception
from ddtrace.trace import Tracer
from tests.profiling.collector import pprof_utils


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


def _raise_value_error() -> None:
    raise ValueError("test value error")


def _handle_value_error() -> None:
    try:
        _raise_value_error()
    except ValueError:
        pass


def _level_3() -> None:
    raise RuntimeError("deep error")


def _level_2() -> None:
    _level_3()


def _level_1() -> None:
    try:
        _level_2()
    except RuntimeError:
        pass


def _raise_value_error_handled() -> None:
    try:
        raise ValueError("value error")
    except ValueError:
        pass


def _raise_type_error_handled() -> None:
    try:
        raise TypeError("type error")
    except TypeError:
        pass


def _raise_runtime_error_handled() -> None:
    try:
        raise RuntimeError("runtime error")
    except RuntimeError:
        pass


def _wrapped_exception_handling() -> None:
    try:
        try:
            raise ValueError("inner error")
        except ValueError:
            raise RuntimeError("outer error")
    except RuntimeError:
        pass


def _deep_recursion(depth: int) -> None:
    if depth == 0:
        raise ValueError("deep error")
    return _deep_recursion(depth - 1)


def _handle_deep_exception() -> None:
    try:
        _deep_recursion(20)
    except ValueError:
        pass


class CustomError(Exception):
    pass


def _raise_custom_error() -> None:
    try:
        raise CustomError("custom exception")
    except CustomError:
        pass


def _thread_raise_value_errors() -> None:
    for _ in range(5):
        try:
            raise ValueError("thread exception")
        except ValueError:
            pass


def _thread_raise_runtime_errors() -> None:
    for _ in range(5):
        try:
            raise RuntimeError("thread exception")
        except RuntimeError:
            pass


def _raise_long_exception_message() -> None:
    try:
        raise ValueError("a" * 1000)
    except ValueError:
        pass


def _lineno_of(func: Callable[..., Any], substring: str) -> int:
    """Return the 1-based line number of the first source line of func containing substring."""
    source_lines, start_lineno = inspect.getsourcelines(func)
    for offset, line in enumerate(source_lines):
        if substring in line:
            return start_lineno + offset
    raise AssertionError(f"{substring!r} not found in source of {func.__name__}")


def test_exception_config_defaults() -> None:
    """Test that exception profiling config has expected default values."""
    from ddtrace.internal.settings.profiling import config as profiling_config
    from ddtrace.internal.settings.profiling import exception_is_available

    assert exception_is_available
    assert profiling_config.exception.enabled is True
    assert profiling_config.exception.sampling_interval == 100
    assert profiling_config.exception.collect_message is False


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


@pytest.mark.subprocess(out=None, err=None)
def test_exception_monitoring_unavailable_raises_collector_unavailable():
    """With every candidate slot taken, start surfaces CollectorUnavailable."""
    import sys

    import pytest

    sys.monitoring.use_tool_id(3, "external-3")
    sys.monitoring.use_tool_id(4, "external-4")

    from ddtrace.internal import service
    from ddtrace.profiling import collector
    from ddtrace.profiling.collector import exception

    collector_instance = exception.ExceptionCollector(sampling_interval=1)
    with pytest.raises(collector.CollectorUnavailable):
        collector_instance.start()
    assert collector_instance.status == service.ServiceStatus.STOPPED
    assert sys.monitoring.get_tool(3) == "external-3"
    assert sys.monitoring.get_tool(4) == "external-4"


@pytest.mark.subprocess(out=None, err=None)
def test_exception_skipped_in_uwsgi_worker_without_fork_hooks():
    """The collector does not enable sys.monitoring in a uWSGI worker forked without the Python fork hooks."""
    from unittest import mock

    from ddtrace.internal import monitoring
    from ddtrace.profiling.collector import exception

    collector_instance = exception.ExceptionCollector(sampling_interval=1)
    with (
        mock.patch("ddtrace.internal.uwsgi.forked_without_fork_hooks", return_value=True),
        mock.patch.object(monitoring, "register_global") as register_global,
    ):
        collector_instance.start()

    register_global.assert_not_called()
    assert monitoring._global_raise_handler is None
    collector_instance.stop()


@pytest.mark.subprocess(out=None, err=None)
def test_exception_second_collector_start_is_rejected():
    """A second collector cannot run alongside the active one or clear its state.

    On Python 3.15+ the asyncio monitoring hook registers with the shared
    multiplexer at import time, so the tool is only fully released when no
    ambient registration exists.
    """
    import sys

    import pytest

    from ddtrace.internal import monitoring
    from ddtrace.internal import service
    from ddtrace.profiling import collector
    from ddtrace.profiling.collector import exception

    first = exception.ExceptionCollector(sampling_interval=1)
    first.start()

    second = exception.ExceptionCollector(sampling_interval=1)
    with pytest.raises(collector.CollectorUnavailable):
        second.start()
    assert second.status == service.ServiceStatus.STOPPED

    # The active collector is untouched by the rejected start.
    assert monitoring._global_raise_handler is not None
    tool_id = monitoring.get_tool_id()
    assert sys.monitoring.get_events(tool_id) & sys.monitoring.events.RAISE

    first.stop()
    assert monitoring._global_raise_handler is None
    if not len(monitoring._registry):
        assert monitoring._tool_id is None


@pytest.mark.subprocess(out=None, err=None)
def test_exception_sampler_setup_failure_does_not_claim_tool():
    """A sampler failure must not leave a global registration behind.

    On Python 3.15+ the asyncio monitoring hook registers with the shared
    multiplexer at import time, so the tool is only fully released when no
    ambient registration exists.
    """
    import os
    import sys
    from unittest import mock

    import pytest

    from ddtrace.internal import monitoring
    from ddtrace.internal import service
    from ddtrace.profiling.collector import exception

    real_urandom = os.urandom
    os.urandom = mock.Mock(side_effect=RuntimeError("sampler setup failed"))
    first = exception.ExceptionCollector(sampling_interval=1)

    ambient = len(monitoring._registry)

    with pytest.raises(RuntimeError, match="sampler setup failed"):
        first.start()

    assert monitoring._global_raise_handler is None
    if not ambient:
        assert monitoring._tool_id is None

    os.urandom = real_urandom
    second = exception.ExceptionCollector(sampling_interval=1)
    second.start()
    try:
        assert second.status == service.ServiceStatus.RUNNING
        assert sys.monitoring.get_events(monitoring.get_tool_id()) & sys.monitoring.events.RAISE
    finally:
        second.stop()


# 5 checks the gaps are discrete; 2**31 - 1 checks a large mean is not truncated (an INT_MAX clamp
# would cut it by about a third).
@pytest.mark.parametrize("mean", [5, 2**31 - 1])
def test_geometric_sampling_distribution(mean: int) -> None:
    """Sampling gaps are geometric on {1, 2, ...} with the configured mean."""
    from ddtrace.profiling.collector._fast_sampling import GeometricSampler

    sampler = GeometricSampler()
    n = 10_000
    samples = [sampler.sample(mean) for _ in range(n)]

    assert all(s >= 1 for s in samples), f"All gaps should be >= 1, got {min(samples)}"

    sample_mean = sum(samples) / n
    expected_variance = mean * mean - mean
    # The sample mean has std sqrt(variance / n); 10 std keeps flakes out.
    assert abs(sample_mean - mean) <= 10 * (expected_variance / n) ** 0.5, f"Expected mean ~{mean}, got {sample_mean}"

    # Geometric gaps have variance mean^2 - mean, while a Poisson draw would give ~mean. The
    # relative std of the sample variance is about sqrt(8 / n) < 3%, so +-30% is ~10 std.
    sample_variance = sum((s - sample_mean) ** 2 for s in samples) / (n - 1)
    assert 0.7 * expected_variance <= sample_variance <= 1.3 * expected_variance, (
        f"Expected variance ~{expected_variance}, got {sample_variance}"
    )


@pytest.mark.parametrize(
    "mean, expected",
    [
        (float("nan"), 0),
        (float("inf"), 0),
        (float("-inf"), 0),
        (0.0, 0),
        (-1.0, 0),
        (0.5, 1),
        (1.0, 1),
        # The draw overflows (except with probability 2**-53) and is clamped to UINT64_MAX / 2, not INT_MAX.
        (sys.float_info.max, 2**63 - 1),
    ],
)
def test_geometric_sampling_edge_means(mean: float, expected: int) -> None:
    from ddtrace.profiling.collector._fast_sampling import GeometricSampler

    assert GeometricSampler().sample(mean) == expected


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


@pytest.mark.parametrize("attribute", ["__class__", "__traceback__"])
def test_exception_callback_contains_attribute_failure(attribute: str) -> None:
    """A failing exception attribute lookup cannot recurse into user code."""

    class FailingTracebackError(Exception):
        def __getattribute__(self, name: str):
            if name == attribute:
                raise RuntimeError("attribute lookup failed")
            return super().__getattribute__(name)

    error = FailingTracebackError("application error")
    with exception.ExceptionCollector(sampling_interval=100):
        try:
            raise error
        except FailingTracebackError as caught:
            assert caught is error


# Pprof profile tests


def test_simple_exception_profiling(tmp_path: Path) -> None:
    """Test that exception type, stack locations, and thread info are captured."""
    output_filename = _setup_profiler(tmp_path, "test_simple_exception")

    with exception.ExceptionCollector(sampling_interval=1):
        for _ in range(10):
            _handle_value_error()

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    assert len(samples) > 0

    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(
            thread_id=_thread.get_ident(),
            thread_name="MainThread",
            exception_type="builtins\\.ValueError",
            locations=[
                pprof_utils.StackLocation(
                    function_name="_raise_value_error",
                    filename="test_exception.py",
                    line_no=_lineno_of(_raise_value_error, "raise ValueError"),
                ),
                pprof_utils.StackLocation(
                    function_name="_handle_value_error",
                    filename="test_exception.py",
                    line_no=_lineno_of(_handle_value_error, "_raise_value_error()"),
                ),
            ],
        ),
        print_samples_on_failure=True,
    )


def test_exception_stack_trace(tmp_path: Path) -> None:
    """Test that a multi-level call chain is captured in the stack trace."""
    output_filename = _setup_profiler(tmp_path, "test_exception_stack")

    with exception.ExceptionCollector(sampling_interval=1):
        for _ in range(10):
            _level_1()

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    assert len(samples) > 0

    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(
            exception_type="builtins\\.RuntimeError",
            locations=[
                pprof_utils.StackLocation(
                    function_name="_level_3",
                    filename="test_exception.py",
                    line_no=_lineno_of(_level_3, "raise RuntimeError"),
                ),
                pprof_utils.StackLocation(
                    function_name="_level_2",
                    filename="test_exception.py",
                    line_no=_lineno_of(_level_2, "_level_3()"),
                ),
                pprof_utils.StackLocation(
                    function_name="_level_1",
                    filename="test_exception.py",
                    line_no=_lineno_of(_level_1, "_level_2()"),
                ),
            ],
        ),
        print_samples_on_failure=True,
    )


def test_multiple_exception_types(tmp_path: Path) -> None:
    """Test that all distinct exception types are captured."""
    output_filename = _setup_profiler(tmp_path, "test_multiple_exceptions")

    with exception.ExceptionCollector(sampling_interval=1):
        for _ in range(10):
            _raise_value_error_handled()
            _raise_type_error_handled()
            _raise_runtime_error_handled()

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    assert len(samples) > 0

    # Verify all three exception types are present
    for exc_type in ["builtins\\.ValueError", "builtins\\.TypeError", "builtins\\.RuntimeError"]:
        pprof_utils.assert_profile_has_sample(
            profile,
            samples=samples,
            expected_sample=pprof_utils.StackEvent(exception_type=exc_type),
            print_samples_on_failure=True,
        )


def test_wrapped_exception_handling(tmp_path: Path) -> None:
    """Test that both inner and outer exceptions are captured in wrapped try-except."""
    output_filename = _setup_profiler(tmp_path, "test_wrapped_exceptions")

    with exception.ExceptionCollector(sampling_interval=1):
        for _ in range(10):
            _wrapped_exception_handling()

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    assert len(samples) > 0

    # Both the inner ValueError and outer RuntimeError should be captured
    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(
            exception_type="builtins\\.ValueError",
            locations=[
                pprof_utils.StackLocation(
                    function_name="_wrapped_exception_handling",
                    filename="test_exception.py",
                    line_no=_lineno_of(_wrapped_exception_handling, 'raise ValueError("inner error")'),
                ),
            ],
        ),
        print_samples_on_failure=True,
    )

    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(
            exception_type="builtins\\.RuntimeError",
            locations=[
                pprof_utils.StackLocation(
                    function_name="_wrapped_exception_handling",
                    filename="test_exception.py",
                    line_no=_lineno_of(_wrapped_exception_handling, 'raise RuntimeError("outer error")'),
                ),
            ],
        ),
        print_samples_on_failure=True,
    )


def test_custom_exception_class(tmp_path: Path) -> None:
    """Test that custom exception classes are tracked with module-qualified names."""
    output_filename = _setup_profiler(tmp_path, "test_custom_exception")

    with exception.ExceptionCollector(sampling_interval=1):
        for _ in range(10):
            _raise_custom_error()

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    assert len(samples) > 0

    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(
            exception_type=".*\\.CustomError",
            locations=[
                pprof_utils.StackLocation(
                    function_name="_raise_custom_error",
                    filename="test_exception.py",
                    line_no=_lineno_of(_raise_custom_error, "raise CustomError"),
                ),
            ],
        ),
        print_samples_on_failure=True,
    )


def test_long_exception_message(tmp_path: Path) -> None:
    """Test that long exception messages are truncated."""
    output_filename = _setup_profiler(tmp_path, "test_long_exception_message")

    with exception.ExceptionCollector(sampling_interval=1, collect_message=True):
        for _ in range(10):
            _raise_long_exception_message()

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    assert len(samples) > 0

    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(exception_message=f"{'a' * 128}\\.\\.\\. \\(truncated\\)"),
        print_samples_on_failure=True,
    )


def test_multithreaded_exception_profiling(tmp_path: Path) -> None:
    """Test exceptions from multiple threads are captured with correct types."""
    output_filename = _setup_profiler(tmp_path, "test_multithreaded")

    with exception.ExceptionCollector(sampling_interval=1):
        threads: list[threading.Thread] = []
        for i in range(3):
            t_val = threading.Thread(target=_thread_raise_value_errors, name=f"ExcThread-{i}")
            t_val.start()
            threads.append(t_val)
            t_rt = threading.Thread(target=_thread_raise_runtime_errors, name=f"RtThread-{i}")
            t_rt.start()
            threads.append(t_rt)

        for t in threads:
            t.join()

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    assert len(samples) > 0

    # Both exception types should be present
    for exc_type in ["builtins\\.ValueError", "builtins\\.RuntimeError"]:
        pprof_utils.assert_profile_has_sample(
            profile,
            samples=samples,
            expected_sample=pprof_utils.StackEvent(exception_type=exc_type),
            print_samples_on_failure=True,
        )

    # Verify samples came from multiple threads
    thread_names: set[str] = set()
    for sample in samples:
        label = pprof_utils.get_label_with_key(profile.string_table, sample, "thread name")
        if label:
            thread_names.add(profile.string_table[label.str])
    assert len(thread_names) > 1, f"Expected multiple thread names, got: {thread_names}"


def test_exception_with_tracer(tmp_path: Path, tracer: Tracer) -> None:
    """Test exception profiling captures samples during active tracer spans."""
    from ddtrace import ext
    from ddtrace.profiling.collector import stack

    output_filename = _setup_profiler(tmp_path, "test_exception_with_tracer")

    tracer._endpoint_call_counter_span_processor.enable()

    with exception.ExceptionCollector(sampling_interval=1):
        with stack.StackCollector(tracer=tracer):
            with tracer.trace("foobar", resource="resource", span_type=ext.SpanTypes.WEB):
                for _ in range(10):
                    try:
                        raise ValueError("traced exception")
                    except ValueError:
                        pass
                time.sleep(0.5)

    ddup.upload(tracer=tracer)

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


def test_exception_message_collection(tmp_path: Path) -> None:
    """Test that exception messages are collected."""
    output_filename = _setup_profiler(tmp_path, "test_exception_message_collection")

    with exception.ExceptionCollector(sampling_interval=1, collect_message=True):
        for _ in range(10):
            try:
                raise ValueError("test exception message")
            except ValueError:
                pass

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    assert len(samples) > 0

    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(exception_message="test exception message"),
        print_samples_on_failure=True,
    )


# Callable type helpers for instrumentation coverage tests


class _ExceptionInMethod:
    def handle(self) -> None:
        try:
            raise ValueError("method error")
        except ValueError:
            pass


class _ExceptionInStaticMethod:
    @staticmethod
    def handle() -> None:
        try:
            raise ValueError("static error")
        except ValueError:
            pass


class _ExceptionInClassMethod:
    @classmethod
    def handle(cls) -> None:
        try:
            raise ValueError("classmethod error")
        except ValueError:
            pass


class _CallableWithException:
    def __call__(self) -> None:
        try:
            raise ValueError("callable error")
        except ValueError:
            pass


def test_exception_in_instance_method(tmp_path: Path) -> None:
    """Test that exceptions in instance methods are captured."""
    output_filename = _setup_profiler(tmp_path, "test_instance_method")

    obj = _ExceptionInMethod()
    with exception.ExceptionCollector(sampling_interval=1):
        for _ in range(10):
            obj.handle()

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    assert len(samples) > 0

    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(
            exception_type="builtins\\.ValueError",
            locations=[
                pprof_utils.StackLocation(
                    function_name="handle",
                    filename="test_exception.py",
                    line_no=_lineno_of(_ExceptionInMethod.handle, "raise ValueError"),
                ),
            ],
        ),
        print_samples_on_failure=True,
    )


def test_exception_in_static_method(tmp_path: Path) -> None:
    """Test that exceptions in static methods are captured."""
    output_filename = _setup_profiler(tmp_path, "test_static_method")

    with exception.ExceptionCollector(sampling_interval=1):
        for _ in range(10):
            _ExceptionInStaticMethod.handle()

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    assert len(samples) > 0

    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(
            exception_type="builtins\\.ValueError",
            locations=[
                pprof_utils.StackLocation(
                    function_name="handle",
                    filename="test_exception.py",
                    line_no=_lineno_of(_ExceptionInStaticMethod.handle, "raise ValueError"),
                ),
            ],
        ),
        print_samples_on_failure=True,
    )


def test_exception_in_class_method(tmp_path: Path) -> None:
    """Test that exceptions in class methods are captured."""
    output_filename = _setup_profiler(tmp_path, "test_class_method")

    with exception.ExceptionCollector(sampling_interval=1):
        for _ in range(10):
            _ExceptionInClassMethod.handle()

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    assert len(samples) > 0

    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(
            exception_type="builtins\\.ValueError",
            locations=[
                pprof_utils.StackLocation(
                    function_name="handle",
                    filename="test_exception.py",
                    line_no=_lineno_of(_ExceptionInClassMethod.handle, "raise ValueError"),
                ),
            ],
        ),
        print_samples_on_failure=True,
    )


def test_exception_in_callable_instance(tmp_path: Path) -> None:
    """Test that exceptions in callable instances (__call__) are captured."""
    output_filename = _setup_profiler(tmp_path, "test_callable_instance")

    obj = _CallableWithException()
    with exception.ExceptionCollector(sampling_interval=1):
        for _ in range(10):
            obj()

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    assert len(samples) > 0

    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(
            exception_type="builtins\\.ValueError",
            locations=[
                pprof_utils.StackLocation(
                    function_name="__call__",
                    filename="test_exception.py",
                    line_no=_lineno_of(_CallableWithException.__call__, "raise ValueError"),
                ),
            ],
        ),
        print_samples_on_failure=True,
    )


def test_exception_uses_push_monotonic_ns() -> None:
    """Verify the exception collector calls push_monotonic_ns with a timestamp in [before, after]."""
    import ddtrace.profiling.collector._exception as _exception_module
    from ddtrace.profiling.collector.exception import ExceptionCollector

    mock_handle: mock.MagicMock = mock.MagicMock()

    before: int = time.monotonic_ns()
    with (
        mock.patch.object(_exception_module, "ddup") as mock_ddup,
        ExceptionCollector(sampling_interval=1),
    ):
        mock_ddup.SampleHandle.return_value = mock_handle

        for _ in range(10):
            try:
                raise ValueError("test")
            except ValueError:
                pass
    after: int = time.monotonic_ns()

    assert mock_handle.push_monotonic_ns.called, "push_monotonic_ns should be called"
    assert not mock_handle.push_absolute_ns.called, "push_absolute_ns should not be called"
    for call in mock_handle.push_monotonic_ns.call_args_list:
        ts: int = call[0][0]
        assert isinstance(ts, int), f"Expected int timestamp, got {type(ts)}"
        assert before <= ts <= after, f"Expected monotonic timestamp in [{before}, {after}], got {ts}"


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


def test_stopiteration_not_sampled(tmp_path: Path) -> None:
    """StopIteration from iterator exhaustion must not appear in exception profiles."""
    output_filename = _setup_profiler(tmp_path, "test_stopiteration")

    with exception.ExceptionCollector(sampling_interval=1):
        for _ in range(100):
            for _item in _CountingIterator(5):
                pass

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename, assert_samples=False)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")

    for sample in samples:
        for loc_id in sample.location_id:
            loc = next(location for location in profile.location if location.id == loc_id)
            for line in loc.line:
                func = profile.function[line.function_id - 1]
                func_name = profile.string_table[func.name]
                assert func_name != "__next__", "StopIteration from __next__ should not appear in exception profiles"


def test_generatorexit_not_sampled(tmp_path: Path) -> None:
    """GeneratorExit from generator.close() must not appear in exception profiles."""
    output_filename = _setup_profiler(tmp_path, "test_generatorexit")

    def _gen() -> Iterator[int]:
        while True:
            yield 1

    with exception.ExceptionCollector(sampling_interval=1):
        for _ in range(100):
            g = _gen()
            next(g)
            g.close()

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename, assert_samples=False)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    generator_exit_samples = []
    for s in samples:
        label = pprof_utils.get_label_with_key(profile.string_table, s, "exception type")
        if label is not None and "GeneratorExit" in profile.string_table[label.str]:
            generator_exit_samples.append(s)
    assert len(generator_exit_samples) == 0, (
        f"Expected no GeneratorExit exception samples, got {len(generator_exit_samples)}"
    )


def test_real_exceptions_still_sampled_with_iterators(tmp_path: Path) -> None:
    """Real exceptions must still be captured even when iterators are also running."""
    output_filename = _setup_profiler(tmp_path, "test_real_with_iterators")

    with exception.ExceptionCollector(sampling_interval=1):
        for _item in _CountingIterator(10):
            pass
        for _ in range(10):
            try:
                raise ValueError("real error")
            except ValueError:
                pass

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    assert len(samples) > 0, "Real ValueError exceptions should still be sampled"

    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(
            exception_type="builtins\\.ValueError",
            locations=[
                pprof_utils.StackLocation(
                    function_name="test_real_exceptions_still_sampled_with_iterators",
                    filename="test_exception.py",
                    line_no=_lineno_of(
                        test_real_exceptions_still_sampled_with_iterators, 'raise ValueError("real error")'
                    ),
                ),
            ],
        ),
        print_samples_on_failure=True,
    )


def _propagate_depth_3() -> None:
    raise ValueError("propagated")


def _propagate_depth_2() -> None:
    _propagate_depth_3()


def _propagate_depth_1() -> None:
    _propagate_depth_2()


def test_raise_fires_once_per_exception(tmp_path: Path) -> None:
    """
    Verify that RAISE fires once at the raise site, not once per unwound frame.
    """
    output_filename = _setup_profiler(tmp_path, "test_raise_fires_once")

    with exception.ExceptionCollector(sampling_interval=1):
        try:
            _propagate_depth_1()
        except ValueError:
            pass

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")

    # With sampling_interval=1 every exception is sampled. ddup aggregates samples
    # with identical stacks into a single pprof row with a summed count value.
    # The invariant we are looking for is that the total exception-samples count for the
    # ValueError we raised must not exceed 1.
    # If RAISE fired once per unwound frame (depth=3), we'd see 3 samples.
    # Filter to only ValueError samples to avoid flakiness from stray internal exceptions.
    sample_type_idx = pprof_utils.get_sample_type_index(profile, "exception-samples")
    value_error_count = 0
    for s in samples:
        label = pprof_utils.get_label_with_key(profile.string_table, s, "exception type")
        if label is not None and "ValueError" in profile.string_table[label.str]:
            value_error_count += s.value[sample_type_idx]
    assert value_error_count == 1, (
        f"Expected 1 ValueError exception event, got {value_error_count}. "
        f"RAISE is firing per unwound frame instead of once at the raise site."
    )


def _full_stack_leaf() -> None:
    raise RuntimeError("leaf error")


def _full_stack_middle() -> None:
    _full_stack_leaf()


def _full_stack_top() -> None:
    try:
        _full_stack_middle()
    except RuntimeError:
        pass


def test_exception_captures_full_python_stack(tmp_path: Path) -> None:
    """
    Test that the captured stack spans from the leaf raise site to the top-level caller.
    """
    output_filename = _setup_profiler(tmp_path, "test_full_stack")

    with exception.ExceptionCollector(sampling_interval=1):
        for _ in range(10):
            _full_stack_top()

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    assert len(samples) > 0

    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(
            exception_type="builtins\\.RuntimeError",
            locations=[
                pprof_utils.StackLocation(
                    function_name="_full_stack_leaf",
                    filename="test_exception.py",
                    line_no=_lineno_of(_full_stack_leaf, "raise RuntimeError"),
                ),
                pprof_utils.StackLocation(
                    function_name="_full_stack_middle",
                    filename="test_exception.py",
                    line_no=_lineno_of(_full_stack_middle, "_full_stack_leaf()"),
                ),
                pprof_utils.StackLocation(
                    function_name="_full_stack_top",
                    filename="test_exception.py",
                    line_no=_lineno_of(_full_stack_top, "_full_stack_middle()"),
                ),
                pprof_utils.StackLocation(
                    function_name="test_exception_captures_full_python_stack",
                    filename="test_exception.py",
                    line_no=_lineno_of(test_exception_captures_full_python_stack, "_full_stack_top()"),
                ),
            ],
        ),
        print_samples_on_failure=True,
    )


def test_sampled_exception_count_scales_to_real_volume(tmp_path: Path) -> None:
    """With sampling_interval=10, the reported count should approximate the real
    exception volume thanks to the per-sample weight.

    Each sampled exception is weighted by sampling_interval, and the gaps between
    samples are geometric with mean sampling_interval, so the sum of weights is an
    unbiased estimate of the true count. With 10,000 exceptions we expect ~1000
    samples whose weights sum to ~10,000 with a standard deviation of ~300; the
    bounds are 5 standard deviations away.
    """
    output_filename = _setup_profiler(tmp_path, "test_scaled_count")
    n_exceptions = 10_000

    with exception.ExceptionCollector(sampling_interval=10):
        for _ in range(n_exceptions):
            try:
                raise ValueError("scaled count test")
            except ValueError:
                pass

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    assert len(samples) > 0

    sample_type_idx = pprof_utils.get_sample_type_index(profile, "exception-samples")
    total_reported = 0
    for s in samples:
        label = pprof_utils.get_label_with_key(profile.string_table, s, "exception type")
        if label is not None and "ValueError" in profile.string_table[label.str]:
            total_reported += s.value[sample_type_idx]

    assert 8_500 <= total_reported <= 11_500, (
        f"Expected scaled exception count ~{n_exceptions} with sampling_interval=10, got {total_reported}"
    )


def test_first_sampling_gap_is_random(tmp_path: Path) -> None:
    """The first gap is drawn like later ones, so a fresh collector can sample before the R-th exception.

    Each of 80 fresh collectors with sampling_interval=2 raises one ValueError, which a random first gap
    samples with probability 1/2: fewer than 10 sampled has probability about 1e-12. A fixed first gap of
    2 samples it only when a stray internal exception (such as a logging cache miss) took the first slot,
    which happens in at most a couple of collectors.
    """
    sampling_interval = 2
    output_filename = _setup_profiler(tmp_path, "test_first_gap")

    for _ in range(80):
        with exception.ExceptionCollector(sampling_interval=sampling_interval):
            _handle_value_error()

    ddup.upload()

    profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(output_filename)
    samples: list[pprof_pb2.Sample] = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    sample_type_idx = pprof_utils.get_sample_type_index(profile, "exception-samples")
    weighted_count = 0
    for s in samples:
        label = pprof_utils.get_label_with_key(profile.string_table, s, "exception type")
        if label is not None and "ValueError" in profile.string_table[label.str]:
            weighted_count += s.value[sample_type_idx]
    # Each sample is weighted by sampling_interval.
    sampled_value_errors = weighted_count // sampling_interval
    assert sampled_value_errors >= 10, f"Only {sampled_value_errors} of 80 collectors sampled their first exception"


@pytest.mark.xfail(
    sys.version_info < (3, 13),
    strict=True,
    raises=(),
    reason="_exception.pyx calls threading.current_thread(), which adds a _DummyThread to threading._active for a "
    "thread not started by threading, and CPython before 3.13 never removes it",
)
@pytest.mark.subprocess(out=None, err=None)
def test_exception_on_raw_thread_leaves_no_dummy_thread() -> None:
    import _thread
    import os
    import sys
    import tempfile
    import threading
    import time

    import pytest

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector import exception
    from tests.profiling.collector import pprof_utils

    test_name = "test_exception_on_raw_thread_leaves_no_dummy_thread"
    pprof_prefix = os.path.join(tempfile.mkdtemp(prefix=test_name), test_name)
    ddup.config(env="test", service=test_name, version="1.0", output_filename=pprof_prefix)
    ddup.start()

    n_threads = 20
    thread_ids: list[int] = []
    thread_ids_lock = _thread.allocate_lock()

    def raise_and_exit() -> None:
        for _ in range(10):
            try:
                raise ValueError("raw thread")
            except ValueError:
                pass
        with thread_ids_lock:
            thread_ids.append(_thread.get_ident())

    active_before = len(threading._active)  # type: ignore[attr-defined]
    with exception.ExceptionCollector(sampling_interval=1):
        for _ in range(n_threads):
            _thread.start_new_thread(raise_and_exit, ())
        deadline = time.monotonic() + 10
        while len(thread_ids) < n_threads:
            if time.monotonic() > deadline:
                pytest.fail(f"only {len(thread_ids)} of {n_threads} threads finished")
            time.sleep(0.01)

    ddup.upload()
    profile = pprof_utils.parse_newest_profile(pprof_prefix + "." + str(os.getpid()))
    samples = pprof_utils.get_samples_with_value_type(profile, "exception-samples")
    thread_id_labels = [pprof_utils.get_label_with_key(profile.string_table, s, "thread id") for s in samples]
    sampled_thread_ids = {label.num for label in thread_id_labels if label is not None}
    assert sampled_thread_ids & set(thread_ids), "no exception was sampled on the raw threads"

    # The threads have finished their work; give them time to exit.
    deadline = time.monotonic() + 5
    while len(threading._active) > active_before and time.monotonic() < deadline:  # type: ignore[attr-defined]
        time.sleep(0.01)
    leaked = len(threading._active) - active_before  # type: ignore[attr-defined]
    if sys.version_info < (3, 13) and leaked > 0:
        pytest.xfail(f"{leaked} _DummyThread objects left in threading._active by {n_threads} exited threads")
    assert leaked == 0, f"{leaked} entries left in threading._active by {n_threads} exited threads"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires os.fork")
@pytest.mark.subprocess(out=None, err=None)
def test_exception_fork_during_callback_resets_reentrancy_guard() -> None:
    """Forking while another thread is inside the exception callback must not wedge the child."""
    import os
    import tempfile
    import threading

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector import _exception as ex

    test_name = "test_exception_fork_during_callback"
    pprof_prefix = os.path.join(tempfile.mkdtemp(prefix=test_name), test_name)
    ddup.config(env="test", service=test_name, version="1.0", output_filename=pprof_prefix)
    ddup.start()

    inside = threading.Event()
    go = threading.Event()

    class Slow(Exception):
        def __str__(self) -> str:
            inside.set()
            go.wait(10)
            return "slow"

    def raise_slow() -> None:
        try:
            raise Slow()
        except Slow:
            pass

    n_exceptions = 50
    collector = ex.ExceptionCollector(sampling_interval=1, collect_message=True)
    collector.start()
    thread = threading.Thread(target=raise_slow)
    thread.start()
    try:
        assert inside.wait(10), "worker thread did not enter exception callback"

        pid = os.fork()
        if pid == 0:
            try:
                for _ in range(n_exceptions):
                    try:
                        raise ValueError("child exception")
                    except ValueError:
                        pass
                seen, sampled = ex._get_and_reset_exception_telemetry()
                if seen < n_exceptions or sampled < n_exceptions:
                    os._exit(2)
            except BaseException:
                os._exit(3)
            os._exit(0)

        _, status = os.waitpid(pid, 0)
        assert os.WIFEXITED(status), f"child did not exit normally: status={status}"
        assert os.WEXITSTATUS(status) == 0, (
            f"child failed to sample exceptions after fork: exit_code={os.WEXITSTATUS(status)}"
        )
    finally:
        go.set()
        thread.join(timeout=10)
        collector.stop()

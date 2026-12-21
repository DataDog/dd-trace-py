import _thread
from collections.abc import Generator
import os
from pathlib import Path
import sys
import threading
import time
from typing import TYPE_CHECKING
from unittest.mock import patch
import uuid

import pytest
from pytest import FixtureRequest
from pytest import MonkeyPatch

from ddtrace import ext
from ddtrace.internal.datadog.profiling import ddup
from ddtrace.internal.profiling.tracer_hooks import link_spans
from ddtrace.profiling.collector import stack
from ddtrace.trace import Tracer
from tests.conftest import get_original_test_name
from tests.profiling.collector import pprof_utils
from tests.profiling.collector.test_utils import upload


if TYPE_CHECKING:
    from tests.profiling.collector.pprof_pb2 import Sample  # pyright: ignore[reportMissingModuleSource]


@pytest.mark.subprocess(
    env=dict(
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_asyncio_native_frame_limit",
    ),
    err=None,
)
def test_asyncio_discovery_ignores_plain_stack_limit() -> None:
    import asyncio
    import os
    import time

    from _ddtrace_native.profiling.stack import _stack

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector import stack
    from tests.profiling.collector import pprof_utils

    pprof_prefix = os.environ["DD_PROFILING_OUTPUT_PPROF"]
    ddup.config(
        env="test",
        service="test",
        version="0.0.0",
        max_nframes=64,
        output_filename=pprof_prefix,
    )
    ddup.start()
    ddup.upload()

    def sync_leaf() -> None:
        time.sleep(0.5)

    def sync_outer() -> None:
        sync_leaf()

    async def inner() -> None:
        sync_outer()

    async def outer() -> None:
        await inner()

    with stack.StackCollector(nframes=1):
        assert _stack._get_frame_limits() == (1, 1024)
        sync_outer()
        asyncio.run(outer())

    ddup.upload()
    profile = pprof_utils.parse_newest_profile(pprof_prefix + "." + str(os.getpid()))

    plain_samples = [
        sample
        for sample in pprof_utils.get_samples_with_value_type(profile, "wall-time")
        if pprof_utils.get_label_with_key(profile.string_table, sample, "task name") is None
    ]
    plain_stack_was_bounded = False
    for sample in plain_samples:
        locations = [pprof_utils.get_location_from_id(profile, location_id) for location_id in sample.location_id]
        if not any(location.function_name == "sync_leaf" for location in locations):
            continue
        python_locations = [
            location
            for location in locations
            if location.filename != "<native>" and not location.function_name.startswith("<")
        ]
        plain_stack_was_bounded = len(python_locations) <= 1 and "omitted>" in locations[-1].function_name
        if plain_stack_was_bounded:
            break

    assert plain_stack_was_bounded

    samples = pprof_utils.get_samples_with_label_key(profile, "task name")
    pprof_utils.assert_profile_has_sample(
        profile,
        samples,
        expected_sample=pprof_utils.StackEvent(
            thread_name="MainThread",
            locations=[
                pprof_utils.StackLocation(function_name="sync_leaf", filename="", line_no=-1),
                pprof_utils.StackLocation(function_name="sync_outer", filename="", line_no=-1),
                pprof_utils.StackLocation(function_name="inner", filename="", line_no=-1),
                pprof_utils.StackLocation(function_name="outer", filename="", line_no=-1),
            ],
        ),
        print_samples_on_failure=True,
    )


def test_push_span(tmp_path: Path, tracer: Tracer) -> None:
    test_name = "test_push_span"
    pprof_prefix = str(tmp_path / test_name)
    output_filename = pprof_prefix + "." + str(os.getpid())

    tracer._endpoint_call_counter_span_processor.enable()

    assert ddup.is_available
    ddup.config(env="test", service=test_name, version="my_version", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    resource = str(uuid.uuid4())
    span_type = ext.SpanTypes.WEB

    with stack.StackCollector(
        link_spans=link_spans(tracer),
    ):
        with tracer.trace("foobar", resource=resource, span_type=span_type) as span:
            span_id = span.span_id
            local_root_span_id = span._local_root.span_id
            for _ in range(10):
                time.sleep(0.1)
    upload(tracer)

    profile = pprof_utils.parse_newest_profile(output_filename)
    samples_with_span_id = pprof_utils.get_samples_with_label_key(profile, "span id")

    samples: list[Sample] = []
    for sample in samples_with_span_id:
        locations = [pprof_utils.get_location_from_id(profile, location_id) for location_id in sample.location_id]
        if any(location.filename.endswith("test_stack.py") for location in locations):
            samples.append(sample)

    assert samples, "No sample found with locations in test_stack.py"

    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(
            span_id=span_id,
            local_root_span_id=local_root_span_id,
            trace_type=span_type,
            trace_endpoint=resource,
        ),
        print_samples_on_failure=True,
    )


def test_push_span_unregister_thread(tmp_path: Path, monkeypatch: MonkeyPatch, tracer: Tracer) -> None:
    with patch("ddtrace.internal.datadog.profiling.stack.unregister_thread") as unregister_thread:
        tracer._endpoint_call_counter_span_processor.enable()

        test_name = "test_push_span_unregister_thread"
        pprof_prefix = str(tmp_path / test_name)
        output_filename = pprof_prefix + "." + str(os.getpid())

        assert ddup.is_available
        ddup.config(env="test", service=test_name, version="my_version", output_filename=pprof_prefix)
        ddup.start()
        ddup.upload()

        resource = str(uuid.uuid4())
        span_type = ext.SpanTypes.WEB

        def target_fun() -> None:
            for _ in range(10):
                time.sleep(0.1)

        with stack.StackCollector(
            link_spans=link_spans(tracer),
        ):
            with tracer.trace("foobar", resource=resource, span_type=span_type) as span:
                span_id = span.span_id
                local_root_span_id = span._local_root.span_id
                t = threading.Thread(target=target_fun)
                t.start()
                t.join()
                thread_id = t.ident
        upload(tracer)

        profile = pprof_utils.parse_newest_profile(output_filename)
        samples_with_span_id = pprof_utils.get_samples_with_label_key(profile, "span id")
        samples: list[Sample] = []
        for sample in samples_with_span_id:
            locations = [pprof_utils.get_location_from_id(profile, location_id) for location_id in sample.location_id]
            if any(location.filename.endswith("test_stack.py") for location in locations):
                samples.append(sample)

        assert samples, "No sample found with locations in test_stack.py"
        pprof_utils.assert_profile_has_sample(
            profile,
            samples=samples,
            expected_sample=pprof_utils.StackEvent(
                span_id=span_id,
                local_root_span_id=local_root_span_id,
                trace_type=span_type,
                trace_endpoint=resource,
            ),
            print_samples_on_failure=True,
        )

        unregister_thread.assert_called_with(thread_id)


def test_push_non_web_span(tmp_path: Path, tracer: Tracer) -> None:
    tracer._endpoint_call_counter_span_processor.enable()

    test_name = "test_push_non_web_span"
    pprof_prefix = str(tmp_path / test_name)
    output_filename = pprof_prefix + "." + str(os.getpid())

    assert ddup.is_available
    ddup.config(env="test", service=test_name, version="my_version", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    resource = str(uuid.uuid4())
    span_type = ext.SpanTypes.SQL

    with stack.StackCollector(
        link_spans=link_spans(tracer),
    ):
        with tracer.trace("foobar", resource=resource, span_type=span_type) as span:
            span_id = span.span_id
            local_root_span_id = span._local_root.span_id
            for _ in range(10):
                time.sleep(0.1)
    upload(tracer)

    profile = pprof_utils.parse_newest_profile(output_filename)
    samples_with_span_id = pprof_utils.get_samples_with_label_key(profile, "span id")
    samples: list[Sample] = []
    for sample in samples_with_span_id:
        locations = [pprof_utils.get_location_from_id(profile, location_id) for location_id in sample.location_id]
        if any(location.filename.endswith("test_stack.py") for location in locations):
            samples.append(sample)

    assert samples, "No sample found with locations in test_stack.py"
    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(
            span_id=span_id,
            local_root_span_id=local_root_span_id,
            trace_type=span_type,
            # trace_endpoint is not set for non-web spans
        ),
        print_samples_on_failure=True,
    )


def test_push_span_none_span_type(tmp_path: Path, tracer: Tracer) -> None:
    # Test for https://github.com/DataDog/dd-trace-py/issues/11141
    test_name = "test_push_span_none_span_type"
    pprof_prefix = str(tmp_path / test_name)
    output_filename = pprof_prefix + "." + str(os.getpid())

    assert ddup.is_available
    ddup.config(env="test", service=test_name, version="my_version", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    tracer._endpoint_call_counter_span_processor.enable()

    resource = str(uuid.uuid4())

    with stack.StackCollector(
        link_spans=link_spans(tracer),
    ):
        # Explicitly set None span_type as the default could change in the
        # future.
        with tracer.trace("foobar", resource=resource, span_type=None) as span:
            span_id = span.span_id
            local_root_span_id = span._local_root.span_id
            for _ in range(10):
                time.sleep(0.1)
    upload(tracer)

    profile = pprof_utils.parse_newest_profile(output_filename)
    samples_with_span_id = pprof_utils.get_samples_with_label_key(profile, "span id")
    samples: list[Sample] = []
    for sample in samples_with_span_id:
        locations = [pprof_utils.get_location_from_id(profile, location_id) for location_id in sample.location_id]
        if any(location.filename.endswith("test_stack.py") for location in locations):
            samples.append(sample)

    assert samples, "No sample found with locations in test_stack.py"
    pprof_utils.assert_profile_has_sample(
        profile,
        samples=samples,
        expected_sample=pprof_utils.StackEvent(
            span_id=span_id,
            local_root_span_id=local_root_span_id,
            # span_type is None
            # trace_endpoint is not set for non-web spans
        ),
        print_samples_on_failure=True,
    )


def _fib(n: int) -> int:
    if n == 1:
        return 1
    elif n == 0:
        return 0
    else:
        return _fib(n - 1) + _fib(n - 2)


# Function to use for stress-test of polling
MAX_FN_NUM = 30
FN_TEMPLATE = """def _f{num}():
  return _f{nump1}()"""

for num in range(MAX_FN_NUM):
    exec(FN_TEMPLATE.format(num=num, nump1=num + 1))

exec(
    f"""def _f{MAX_FN_NUM}():
    try:
      raise ValueError('test')
    except Exception:
      time.sleep(2)"""
)


# if you don't need to check the output profile, you can use this fixture
@pytest.fixture
def tracer_and_collector(
    tracer: Tracer, request: FixtureRequest, tmp_path: Path
) -> Generator[tuple[Tracer, stack.StackCollector], None, None]:
    test_name = get_original_test_name(request)
    pprof_prefix = str(tmp_path / test_name)

    assert ddup.is_available
    ddup.config(env="test", service=test_name, version="my_version", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    c = stack.StackCollector(link_spans=link_spans(tracer))
    c.start()
    try:
        yield tracer, c
    finally:
        c.stop()
        upload(tracer)


def test_collect_span_id(tracer: Tracer, tmp_path: Path) -> None:
    test_name = "test_collect_span_id"
    pprof_prefix = str(tmp_path / test_name)
    output_filename = pprof_prefix + "." + str(os.getpid())

    assert ddup.is_available
    ddup.config(env="test", service=test_name, version="my_version", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    tracer._endpoint_call_counter_span_processor.enable()
    with stack.StackCollector(link_spans=link_spans(tracer)):
        resource = str(uuid.uuid4())
        span_type = ext.SpanTypes.WEB
        with tracer.start_span("foobar", activate=True, resource=resource, span_type=span_type) as span:
            for _ in range(10):
                time.sleep(0.1)
            span_id = span.span_id
            local_root_span_id = span._local_root.span_id

    upload(tracer)

    profile = pprof_utils.parse_newest_profile(output_filename)
    samples = pprof_utils.get_samples_with_label_key(profile, "trace endpoint")
    pprof_utils.assert_profile_has_sample(
        profile,
        samples,
        expected_sample=pprof_utils.StackEvent(
            thread_id=_thread.get_ident(),
            span_id=span_id,
            trace_type=span_type,
            local_root_span_id=local_root_span_id,
            trace_endpoint=resource,
            locations=[
                pprof_utils.StackLocation(
                    filename=os.path.basename(__file__),
                    function_name=test_name,
                    line_no=test_collect_span_id.__code__.co_firstlineno + 16,
                )
            ],
        ),
        print_samples_on_failure=True,
    )


def test_collect_span_resource_after_finish(tracer: Tracer, tmp_path: Path, request: FixtureRequest) -> None:
    test_name = get_original_test_name(request)
    pprof_prefix = str(tmp_path / test_name)
    output_filename = pprof_prefix + "." + str(os.getpid())

    ddup.config(env="test", service=test_name, version="my_version", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    tracer._endpoint_call_counter_span_processor.enable()
    with stack.StackCollector(link_spans=link_spans(tracer)):
        resource = str(uuid.uuid4())
        span_type = ext.SpanTypes.WEB
        span = tracer.start_span("foobar", activate=True, span_type=span_type, resource=resource)
        for _ in range(10):
            time.sleep(0.1)
    upload(tracer)
    span.finish()

    profile = pprof_utils.parse_newest_profile(output_filename)
    samples = profile.sample
    pprof_utils.assert_profile_has_sample(
        profile,
        samples,
        expected_sample=pprof_utils.StackEvent(
            thread_id=_thread.get_ident(),
            span_id=span.span_id,
            trace_type=span_type,
            # Looks like the endpoint is not collected if the span is not finished
            # trace_endpoint=resource,
            locations=[
                pprof_utils.StackLocation(
                    filename=os.path.basename(__file__),
                    function_name=test_name,
                    line_no=test_collect_span_resource_after_finish.__code__.co_firstlineno + 15,
                )
            ],
        ),
        print_samples_on_failure=True,
    )


def test_resource_not_collected(tmp_path: Path, tracer: Tracer) -> None:
    test_name = "test_resource_not_collected"
    pprof_prefix = str(tmp_path / test_name)
    output_filename = pprof_prefix + "." + str(os.getpid())

    assert ddup.is_available
    ddup.config(env="test", service=test_name, version="my_version", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    with stack.StackCollector(link_spans=link_spans(tracer)):
        # Give the Profiler some time to start
        time.sleep(0.1)

        resource = str(uuid.uuid4())
        span_type = ext.SpanTypes.WEB
        with tracer.start_span("foobar", activate=True, resource=resource, span_type=span_type) as span:
            _fib(35)

    upload(tracer)

    profile = pprof_utils.parse_newest_profile(output_filename)
    pprof_utils.assert_profile_has_sample(
        profile,
        profile.sample,
        expected_sample=pprof_utils.StackEvent(
            thread_id=_thread.get_ident(),
            span_id=span.span_id,
            trace_type=span_type,
            locations=[
                pprof_utils.StackLocation(
                    filename=os.path.basename(__file__),
                    function_name=test_name,
                    line_no=test_resource_not_collected.__code__.co_firstlineno + 17,
                )
            ],
        ),
        print_samples_on_failure=True,
    )


def test_collect_nested_span_id(tmp_path: Path, tracer: Tracer, request: FixtureRequest) -> None:
    test_name = get_original_test_name(request)
    pprof_prefix = str(tmp_path / test_name)
    output_filename = pprof_prefix + "." + str(os.getpid())

    assert ddup.is_available
    ddup.config(env="test", service=test_name, version="my_version", output_filename=pprof_prefix)
    ddup.start()
    ddup.upload()

    tracer._endpoint_call_counter_span_processor.enable()
    with stack.StackCollector(link_spans=link_spans(tracer)):
        resource = str(uuid.uuid4())
        span_type = ext.SpanTypes.WEB
        with tracer.start_span("foobar", activate=True, resource=resource, span_type=span_type):
            with tracer.start_span("foobar", activate=True, resource=resource, span_type=span_type) as child_span:
                for _ in range(10):
                    time.sleep(0.1)
    upload(tracer)

    profile = pprof_utils.parse_newest_profile(output_filename)
    samples = pprof_utils.get_samples_with_label_key(profile, "span id")
    pprof_utils.assert_profile_has_sample(
        profile,
        samples,
        expected_sample=pprof_utils.StackEvent(
            thread_id=_thread.get_ident(),
            span_id=child_span.span_id,
            trace_type=span_type,
            local_root_span_id=child_span._local_root.span_id,
            trace_endpoint=resource,
            locations=[
                pprof_utils.StackLocation(
                    filename=os.path.basename(__file__),
                    function_name=test_name,
                    line_no=test_collect_nested_span_id.__code__.co_firstlineno + 17,
                )
            ],
        ),
        print_samples_on_failure=True,
    )


def test_stress_trace_collection(tracer_and_collector: tuple[Tracer, stack.StackCollector]) -> None:
    tracer, _ = tracer_and_collector

    def _trace() -> None:
        for _ in range(5000):
            with tracer.trace("hello"):
                time.sleep(0.001)

    NB_THREADS = 30

    threads = []
    for _ in range(NB_THREADS):
        t = threading.Thread(target=_trace)
        threads.append(t)

    for t in threads:
        t.start()

    for t in threads:
        t.join()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="fork test only on linux")
@pytest.mark.subprocess(
    ddtrace_run=True,
    env=dict(
        DD_PROFILING_ENABLED="true",
        DD_PROFILING_OUTPUT_PPROF="/tmp/test_span_id_in_profile_after_fork_ddtrace_run",
    ),
    err=None,
)
def test_span_id_in_profile_after_fork() -> None:
    """Same as test_span_id_in_profile_after_fork but exercising the real user path:
    ddtrace-run with DD_PROFILING_ENABLED=true.  The profiler and tracer are both
    bootstrapped automatically; no manual ddup/StackCollector setup is needed.
    """
    import os
    import time

    import ddtrace
    import ddtrace.profiling.bootstrap as bootstrap
    from tests.profiling.collector import pprof_utils

    tracer = ddtrace.tracer
    pprof_prefix = os.environ["DD_PROFILING_OUTPUT_PPROF"]

    with tracer.trace("job", resource="delancie-job") as root_span:
        span_id = root_span.span_id
        local_root_span_id = root_span._local_root.span_id

        pid = os.fork()
        if pid == 0:
            # child
            # Give some time for the sampler to capture samples
            end = time.monotonic() + 2
            while time.monotonic() < end:
                time.sleep(0.05)

            bootstrap.profiler._profiler._scheduler.flush()  # type: ignore[union-attr]

            child_output = pprof_prefix + "." + str(os.getpid())
            profile = pprof_utils.parse_newest_profile(child_output)
            samples_with_span_id = pprof_utils.get_samples_with_label_key(profile, "span id")

            try:
                pprof_utils.assert_profile_has_sample(
                    profile,
                    samples=samples_with_span_id,
                    expected_sample=pprof_utils.StackEvent(
                        span_id=span_id,
                        local_root_span_id=local_root_span_id,
                    ),
                    print_samples_on_failure=True,
                )
            except AssertionError as e:
                print(
                    f"FAIL: no profile sample in child carries span_id={span_id} / "
                    f"local_root_span_id={local_root_span_id}.\n"
                    "SpanLinks was not repopulated after fork.\n"
                    f"AssertionError: {e}"
                )
                os._exit(1)
            os._exit(0)
        else:
            # parent process
            _, status = os.waitpid(pid, 0)
            exit_code = os.waitstatus_to_exitcode(status)
            assert exit_code == 0, (
                "Child process failed: profile samples after fork did not contain the expected span_id. "
                "The Trace to Profile link is broken for forked processes."
            )

from __future__ import annotations

import _thread
import glob
import os
import pickle
import sys
import threading
from typing import Callable
from typing import Union
import uuid

import pytest

from ddtrace import ext
from ddtrace._trace.span import Span
from ddtrace._trace.tracer import Tracer
from ddtrace.internal.datadog.profiling import ddup
from ddtrace.profiling.collector.threading import ThreadingBoundedSemaphoreCollector
from ddtrace.profiling.collector.threading import ThreadingConditionCollector
from ddtrace.profiling.collector.threading import ThreadingLockCollector
from ddtrace.profiling.collector.threading import ThreadingRLockCollector
from ddtrace.profiling.collector.threading import ThreadingSemaphoreCollector
from tests.profiling.collector import pprof_utils
from tests.profiling.collector.lock.lock_test_common import assert_pep604_type_union_syntax
from tests.profiling.collector.lock_utils import LineNo
from tests.profiling.collector.lock_utils import get_lock_linenos
from tests.profiling.collector.lock_utils import init_linenos
from tests.profiling.collector.pprof_utils import pprof_pb2  # type: ignore[attr-defined]
from tests.profiling.collector.test_utils import upload


PY_311_OR_ABOVE = sys.version_info[:2] >= (3, 11)

# threading.Lock and threading.RLock are factory functions that return _thread types.
# We reference the underlying _thread types directly to avoid creating instances at import time.
# threading.Semaphore, threading.BoundedSemaphore, and threading.Condition are Python classes, not factory functions.
LockTypeInst = Union[
    _thread.LockType, _thread.RLock, threading.Semaphore, threading.BoundedSemaphore, threading.Condition
]
LockTypeClass = type[LockTypeInst]

# type alias for collector instances
CollectorTypeInst = Union[
    ThreadingLockCollector,
    ThreadingRLockCollector,
    ThreadingSemaphoreCollector,
    ThreadingBoundedSemaphoreCollector,
    ThreadingConditionCollector,
]
CollectorTypeClass = type[CollectorTypeInst]


# Module-level globals for testing global lock profiling


class TestBar:
    pass


init_linenos(__file__)


# Helper classes for testing lock collector


# Should not crash, name may or may not be set depending on stack depth
# but we shouldn't assert a specific value


class LockCollectorTestBase:
    """Minimal base class providing ddup setup/teardown for lock collector tests.

    Subclasses must define:
    - collector_class: The collector class to use (e.g., ThreadingLockCollector)
    - lock_class: The lock class to use (e.g., threading.Lock)
    """

    @property
    def collector_class(self) -> CollectorTypeClass:
        raise NotImplementedError("Child classes must implement collector_class")

    @property
    def lock_class(self) -> LockTypeClass:
        raise NotImplementedError("Child classes must implement lock_class")

    # setup_method and teardown_method which will be called before and after
    # each test method, respectively, part of pytest api.
    def setup_method(self, method: Callable[..., None]) -> None:
        self.test_name: str = method.__qualname__ if PY_311_OR_ABOVE else method.__name__
        self.pprof_prefix: str = "/tmp" + os.sep + self.test_name
        # The output filename will be /tmp/method_name.<pid>.<counter>.
        # The counter number is incremented for each test case, as the tests are
        # all run in a single process and share the same exporter.
        self.output_filename: str = self.pprof_prefix + "." + str(os.getpid())

        # ddup is available when the native module is compiled
        assert ddup.is_available, "ddup is not available"
        ddup.config(
            env="test",
            service=self.test_name,
            version="my_version",
            output_filename=self.pprof_prefix,
        )  # pyright: ignore[reportCallIssue]
        ddup.start()

        # Clear any accumulated samples that have been created by other unrelated tests
        # and that may interfere with our tests.
        ddup.upload()

    def teardown_method(self) -> None:
        # Clear any accumulated samples that have not been uploaded and may interfere
        # with subsequent tests.
        ddup.upload()

        # might be unnecessary but this will ensure that the file is removed
        # after each successful test, and when a test fails it's easier to
        # pinpoint and debug.
        for f in glob.glob(self.output_filename + ".*"):
            try:
                os.remove(f)
            except Exception as e:
                print(f"Error removing file: {e}")

    @pytest.mark.skipif(sys.version_info < (3, 10), reason="PEP 604 type union syntax requires Python 3.10+")
    def test_pep604_type_union_syntax(self) -> None:
        """Test that PEP 604 type union syntax works with wrapped lock classes.

        Reproduces https://github.com/DataDog/dd-trace-py/issues/16375
        Skips when the lock is a factory function (e.g., threading.Lock) rather than a type.
        """
        with self.collector_class(module=threading, capture_pct=100):
            assert_pep604_type_union_syntax(self.lock_class)  # type: ignore[arg-type]


class TestGenericLockProfiling(LockCollectorTestBase):
    """Generic lock profiling tests that run once with threading.Lock.

    These tests verify the core profiling infrastructure which is shared across
    all lock types. Running them once with Lock is sufficient since:
    - All lock types use the same _ProfiledLock wrapper
    - The profiling logic (sampling, stack traces, ddup integration) is identical
    - Lock-type-specific behavior is tested in dedicated test classes
    """

    @property
    def collector_class(self) -> type[ThreadingLockCollector]:
        return ThreadingLockCollector

    @property
    def lock_class(self) -> type[threading.Lock]:
        return threading.Lock

    def _assert_pickle_roundtrip(self, obj: object, wrapped_type: type) -> Union[LockTypeClass, LockTypeInst]:
        """Helper to verify an object can be pickled and unwraps correctly."""
        assert isinstance(obj, wrapped_type)
        unpickled = pickle.loads(pickle.dumps(obj))
        assert not isinstance(unpickled, wrapped_type)
        return unpickled  # type: ignore[no-any-return]

    def test_lock_events_tracer(self, tracer: Tracer) -> None:
        tracer._endpoint_call_counter_span_processor.enable()
        resource: str = str(uuid.uuid4())
        span_type: str = ext.SpanTypes.WEB
        with self.collector_class(
            module=threading,
            current_span=tracer.current_span,
            capture_pct=100,
        ):
            lock1: LockTypeInst = self.lock_class()  # !CREATE! test_lock_events_tracer_1
            lock1.acquire()  # !ACQUIRE! test_lock_events_tracer_1
            with tracer.trace("test", resource=resource, span_type=span_type) as t:
                lock2: LockTypeInst = self.lock_class()  # !CREATE! test_lock_events_tracer_2
                lock2.acquire()  # !ACQUIRE! test_lock_events_tracer_2
                lock1.release()  # !RELEASE! test_lock_events_tracer_1
                span_id: int = t.span_id

            lock2.release()  # !RELEASE! test_lock_events_tracer_2
        upload(tracer)

        linenos1: LineNo = get_lock_linenos("test_lock_events_tracer_1")
        linenos2: LineNo = get_lock_linenos("test_lock_events_tracer_2")

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos1,
                    lock_name="lock1",
                ),
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos2,
                    lock_name="lock2",
                    span_id=span_id,
                    trace_endpoint=resource,
                    trace_type=span_type,
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos1,
                    lock_name="lock1",
                    span_id=span_id,
                    trace_endpoint=resource,
                    trace_type=span_type,
                ),
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos2,
                    lock_name="lock2",
                ),
            ],
        )

    def test_lock_events_tracer_non_web(self, tracer: Tracer) -> None:
        tracer._endpoint_call_counter_span_processor.enable()
        resource: str = str(uuid.uuid4())
        span_type: str = ext.SpanTypes.SQL
        with self.collector_class(
            module=threading,
            current_span=tracer.current_span,
            capture_pct=100,
        ):
            with tracer.trace("test", resource=resource, span_type=span_type) as t:
                lock2: LockTypeInst = self.lock_class()  # !CREATE! test_lock_events_tracer_non_web
                lock2.acquire()  # !ACQUIRE! test_lock_events_tracer_non_web
                span_id: int = t.span_id

            lock2.release()  # !RELEASE! test_lock_events_tracer_non_web
        upload(tracer)

        linenos2: LineNo = get_lock_linenos("test_lock_events_tracer_non_web")

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos2,
                    lock_name="lock2",
                    span_id=span_id,
                    # no trace endpoint for non-web spans
                    trace_type=span_type,
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos2,
                    lock_name="lock2",
                ),
            ],
        )

    def test_lock_events_tracer_late_finish(self, tracer: Tracer) -> None:
        tracer._endpoint_call_counter_span_processor.enable()
        resource: str = str(uuid.uuid4())
        span_type: str = ext.SpanTypes.WEB
        with self.collector_class(
            module=threading,
            current_span=tracer.current_span,
            capture_pct=100,
        ):
            lock1: LockTypeInst = self.lock_class()  # !CREATE! test_lock_events_tracer_late_finish_1
            lock1.acquire()  # !ACQUIRE! test_lock_events_tracer_late_finish_1
            span: Span = tracer.start_span(name="test", span_type=span_type)  # pyright: ignore[reportCallIssue]
            lock2: LockTypeInst = self.lock_class()  # !CREATE! test_lock_events_tracer_late_finish_2
            lock2.acquire()  # !ACQUIRE! test_lock_events_tracer_late_finish_2
            lock1.release()  # !RELEASE! test_lock_events_tracer_late_finish_1
            lock2.release()  # !RELEASE! test_lock_events_tracer_late_finish_2
        span.resource = resource
        span.finish()
        upload(tracer)

        linenos1: LineNo = get_lock_linenos("test_lock_events_tracer_late_finish_1")
        linenos2: LineNo = get_lock_linenos("test_lock_events_tracer_late_finish_2")

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos1,
                    lock_name="lock1",
                ),
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos2,
                    lock_name="lock2",
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos1,
                    lock_name="lock1",
                ),
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos2,
                    lock_name="lock2",
                ),
            ],
        )

    def test_resource_not_collected(self, tracer: Tracer) -> None:
        tracer._endpoint_call_counter_span_processor.enable()
        resource: str = str(uuid.uuid4())
        span_type: str = ext.SpanTypes.WEB
        with self.collector_class(
            module=threading,
            current_span=tracer.current_span,
            capture_pct=100,
        ):
            lock1: LockTypeInst = self.lock_class()  # !CREATE! test_resource_not_collected_1
            lock1.acquire()  # !ACQUIRE! test_resource_not_collected_1
            with tracer.trace("test", resource=resource, span_type=span_type) as t:
                lock2: LockTypeInst = self.lock_class()  # !CREATE! test_resource_not_collected_2
                lock2.acquire()  # !ACQUIRE! test_resource_not_collected_2
                lock1.release()  # !RELEASE! test_resource_not_collected_1
                span_id: int = t.span_id
            lock2.release()  # !RELEASE! test_resource_not_collected_2
        upload(tracer)

        linenos1: LineNo = get_lock_linenos("test_resource_not_collected_1")
        linenos2: LineNo = get_lock_linenos("test_resource_not_collected_2")

        profile: pprof_pb2.Profile = pprof_utils.parse_newest_profile(self.output_filename)
        pprof_utils.assert_lock_events(
            profile,
            expected_acquire_events=[
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos1,
                    lock_name="lock1",
                ),
                pprof_utils.LockAcquireEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos2,
                    lock_name="lock2",
                    span_id=span_id,
                    trace_endpoint=None,
                    trace_type=span_type,
                ),
            ],
            expected_release_events=[
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos1,
                    lock_name="lock1",
                    span_id=span_id,
                    trace_endpoint=None,
                    trace_type=span_type,
                ),
                pprof_utils.LockReleaseEvent(
                    caller_name=self.test_name,
                    filename=os.path.basename(__file__),
                    linenos=linenos2,
                    lock_name="lock2",
                ),
            ],
        )


class TestThreadingConditionCollector(LockCollectorTestBase):
    """Test threading.Condition-specific profiling behavior.

    Generic profiling tests are in TestGenericLockProfiling.
    This class can be extended with Condition-specific tests (e.g., wait/notify behavior).
    """

    @property
    def collector_class(self) -> type[ThreadingConditionCollector]:
        return ThreadingConditionCollector

    @property
    def lock_class(self) -> type[threading.Condition]:
        return threading.Condition


# -- Per-module lock filtering (DD_PROFILING_LOCK_EXCLUDE_MODULES) -----------

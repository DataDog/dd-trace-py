from collections import Counter
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from time import sleep
from unittest import mock

import celery
from celery.exceptions import Retry
import pytest

from ddtrace.constants import ERROR_MSG
from ddtrace.contrib.internal.celery.patch import patch
from ddtrace.contrib.internal.celery.patch import unpatch
import ddtrace.internal.forksafe as forksafe
from ddtrace.propagation.http import HTTPPropagator
from ddtrace.trace import Context

from ...utils import override_global_config
from ...utils import terminate_process_group
from .base import BACKEND_URL
from .base import BROKER_URL
from .base import CeleryBaseTestCase


_CELERY_DERIVES_REQUEST_HEADERS = celery.VERSION >= (5, 3)


class MyException(Exception):
    pass


class CeleryIntegrationTask(CeleryBaseTestCase):
    """Ensures that the tracer works properly with a real Celery application
    without breaking the Application or Task API.
    """

    def tearDown(self):
        super().tearDown()
        for file_path in ("celerybeat-schedule.bak", "celerybeat-schedule.dat", "celerybeat-schedule.dir"):
            Path(file_path).unlink(missing_ok=True)

    def test_concurrent_delays(self):
        # it should create one trace for each delayed execution
        @self.app.task
        def fn_task():
            return 42

        results = [fn_task.delay() for _ in range(100)]

        for result in results:
            assert result.get(timeout=self.ASYNC_GET_TIMEOUT) == 42

        # Wait for all spans to finish
        sleep(0.5)
        traces = self.pop_traces()
        assert len(traces) == (200 if self.ASYNC_USE_CELERY_FIXTURES else 100)

    def test_idempotent_patch(self):
        # calling patch() twice doesn't have side effects
        patch()

        @self.app.task
        def fn_task():
            return 42

        t = fn_task.apply()
        assert t.successful()
        assert 42 == t.result

        traces = self.pop_traces()
        assert 1 == len(traces)
        assert 1 == len(traces[0])

    def test_idempotent_unpatch(self):
        # calling unpatch() twice doesn't have side effects
        unpatch()
        unpatch()

        @self.app.task
        def fn_task():
            return 42

        t = fn_task.apply()
        assert t.successful()
        assert 42 == t.result

        traces = self.pop_traces()
        assert 0 == len(traces)

    def test_fn_task_run(self):
        # the body of the function is not instrumented so calling it
        # directly doesn't create a trace
        @self.app.task
        def fn_task():
            return 42

        t = fn_task.run()
        assert t == 42

        traces = self.pop_traces()
        assert 0 == len(traces)

    def test_fn_task_call(self):
        # the body of the function is not instrumented so calling it
        # directly doesn't create a trace
        @self.app.task
        def fn_task():
            return 42

        t = fn_task()
        assert t == 42

        traces = self.pop_traces()
        assert 0 == len(traces)

    def test_fn_task_apply(self):
        # it should execute a traced task with a returning value
        @self.app.task
        def fn_task():
            return 42

        t = fn_task.apply()
        assert t.successful()
        assert 42 == t.result

        traces = self.pop_traces()
        assert 1 == len(traces)
        assert 1 == len(traces[0])
        span = traces[0][0]

        self.assert_is_measured(span)
        assert span.error == 0
        assert span.name == "celery.run"
        assert span.resource == "tests.contrib.celery.test_integration.fn_task"
        assert span.service == "celery-worker"
        assert span.span_type == "worker"
        assert span.get_tag("celery.id") == t.task_id
        assert span.get_tag("celery.action") == "run"
        assert span.get_tag("celery.state") == "SUCCESS"
        assert span.get_tag("component") == "celery"
        assert span.get_tag("span.kind") == "consumer"

    def test_fn_task_apply_bind(self):
        # it should execute a traced task with a returning value
        @self.app.task(bind=True)
        def fn_task(self):
            return self

        t = fn_task.apply()
        assert t.successful()
        assert "fn_task" in t.result.name

        traces = self.pop_traces()
        assert 1 == len(traces)
        assert 1 == len(traces[0])
        span = traces[0][0]

        self.assert_is_measured(span)
        assert span.error == 0
        assert span.name == "celery.run"
        assert span.resource == "tests.contrib.celery.test_integration.fn_task"
        assert span.service == "celery-worker"
        assert span.get_tag("celery.id") == t.task_id
        assert span.get_tag("celery.action") == "run"
        assert span.get_tag("celery.state") == "SUCCESS"
        assert span.get_tag("component") == "celery"
        assert span.get_tag("span.kind") == "consumer"

    def test_fn_task_apply_async(self):
        # it should execute a traced async task that has parameters
        @self.app.task
        def fn_task_parameters(user, force_logout=False):
            return (user, force_logout)

        t = fn_task_parameters.apply_async(args=["user"], kwargs={"force_logout": True})
        assert tuple(t.get(timeout=self.ASYNC_GET_TIMEOUT)) == ("user", True)

        traces = self.pop_traces()

        if self.ASYNC_USE_CELERY_FIXTURES:
            assert 2 == len(traces)
            assert 1 == len(traces[0])
            assert 1 == len(traces[1])
            async_span = traces[0][0]
            run_span = traces[1][0]

            self.assert_is_measured(async_span)
            assert async_span.error == 0
            assert async_span.name == "celery.apply"
            assert async_span.resource == "tests.contrib.celery.test_integration.fn_task_parameters"
            assert async_span.service == "celery-producer"
            assert async_span.get_tag("celery.id") == t.task_id
            assert async_span.get_tag("celery.action") == "apply_async"
            assert async_span.get_tag("celery.routing_key") == "celery"
            assert async_span.get_tag("component") == "celery"
            assert async_span.get_tag("span.kind") == "producer"
            assert async_span.get_tag("out.host") == "memory://"
        else:
            assert 1 == len(traces)
            assert 1 == len(traces[0])
            run_span = traces[0][0]

        self.assert_is_measured(run_span)
        assert run_span.error == 0
        assert run_span.name == "celery.run"
        assert run_span.resource == "tests.contrib.celery.test_integration.fn_task_parameters"
        assert run_span.service == "celery-worker"
        assert run_span.get_tag("celery.id") == t.task_id
        assert run_span.get_tag("celery.action") == "run"
        assert run_span.get_tag("component") == "celery"
        assert run_span.get_tag("span.kind") == "consumer"

    def test_fn_task_delay(self):
        # using delay shorthand must preserve arguments
        @self.app.task
        def fn_task_parameters(user, force_logout=False):
            return (user, force_logout)

        t = fn_task_parameters.delay("user", force_logout=True)
        assert tuple(t.get(timeout=self.ASYNC_GET_TIMEOUT)) == ("user", True)

        traces = self.pop_traces()

        if self.ASYNC_USE_CELERY_FIXTURES:
            assert 2 == len(traces)
            assert 1 == len(traces[0])
            assert 1 == len(traces[1])
            async_span = traces[0][0]
            run_span = traces[1][0]

            self.assert_is_measured(async_span)
            assert async_span.error == 0
            assert async_span.name == "celery.apply"
            assert async_span.resource == "tests.contrib.celery.test_integration.fn_task_parameters"
            assert async_span.service == "celery-producer"
            assert async_span.get_tag("celery.id") == t.task_id
            assert async_span.get_tag("celery.action") == "apply_async"
            assert async_span.get_tag("celery.routing_key") == "celery"
            assert async_span.get_tag("component") == "celery"
            assert async_span.get_tag("span.kind") == "producer"
            assert async_span.get_tag("out.host") == "memory://"
        else:
            assert 1 == len(traces)
            assert 1 == len(traces[0])
            run_span = traces[0][0]

        self.assert_is_measured(run_span)
        assert run_span.error == 0
        assert run_span.name == "celery.run"
        assert run_span.resource == "tests.contrib.celery.test_integration.fn_task_parameters"
        assert run_span.service == "celery-worker"
        assert run_span.get_tag("celery.id") == t.task_id
        assert run_span.get_tag("celery.action") == "run"
        assert run_span.get_tag("component") == "celery"
        assert run_span.get_tag("span.kind") == "consumer"

    def test_fn_exception(self):
        # it should catch exceptions in task functions
        @self.app.task
        def fn_exception():
            raise Exception("Task class is failing")

        t = fn_exception.apply()
        assert t.failed()
        assert "Task class is failing" in t.traceback

        traces = self.pop_traces()
        assert 1 == len(traces)
        assert 1 == len(traces[0])
        span = traces[0][0]

        self.assert_is_measured(span)
        assert span.name == "celery.run"
        assert span.resource == "tests.contrib.celery.test_integration.fn_exception"
        assert span.service == "celery-worker"
        assert span.get_tag("celery.id") == t.task_id
        assert span.get_tag("celery.action") == "run"
        assert span.get_tag("celery.state") == "FAILURE"
        assert span.error == 1
        assert span.get_tag("component") == "celery"
        assert span.get_tag("span.kind") == "consumer"
        assert span.get_tag(ERROR_MSG) == "Task class is failing"
        assert "Traceback (most recent call last)" in span.get_tag("error.stack")
        assert "Task class is failing" in span.get_tag("error.stack")

    def test_fn_exception_expected(self):
        # it should catch exceptions in task functions
        @self.app.task(throws=(MyException,))
        def fn_exception():
            raise MyException("Task class is failing")

        t = fn_exception.apply()
        assert t.failed()
        assert "Task class is failing" in t.traceback

        traces = self.pop_traces()
        assert 1 == len(traces)
        assert 1 == len(traces[0])
        span = traces[0][0]

        self.assert_is_measured(span)
        assert span.name == "celery.run"
        assert span.resource == "tests.contrib.celery.test_integration.fn_exception"
        assert span.service == "celery-worker"
        assert span.get_tag("celery.id") == t.task_id
        assert span.get_tag("celery.action") == "run"
        assert span.get_tag("celery.state") == "FAILURE"
        assert span.get_tag("component") == "celery"
        assert span.get_tag("span.kind") == "consumer"
        assert span.error == 0

    def test_fn_retry_exception(self):
        # it should not catch retry exceptions in task functions
        @self.app.task
        def fn_exception():
            raise Retry("Task class is being retried")

        t = fn_exception.apply()
        assert not t.failed()
        assert "Task class is being retried" in t.traceback

        traces = self.pop_traces()
        assert 1 == len(traces)
        assert 1 == len(traces[0])
        span = traces[0][0]

        self.assert_is_measured(span)
        assert span.name == "celery.run"
        assert span.resource == "tests.contrib.celery.test_integration.fn_exception"
        assert span.service == "celery-worker"
        assert span.get_tag("celery.id") == t.task_id
        assert span.get_tag("celery.action") == "run"
        assert span.get_tag("celery.state") == "RETRY"
        assert span.get_tag("celery.retry.reason") == "Task class is being retried"
        assert span.get_tag("component") == "celery"
        assert span.get_tag("span.kind") == "consumer"

        # This type of retrying should not be marked as an exception
        assert span.error == 0
        assert not span.get_tag(ERROR_MSG)
        assert not span.get_tag("error.stack")

    def test_class_task(self):
        # it should execute class based tasks with a returning value
        class BaseTask(self.app.Task):
            def run(self):
                return 42

        t = BaseTask()
        # register the Task class if it's available (required in Celery 4.0+)
        register_task = getattr(self.app, "register_task", None)
        if register_task is not None:
            register_task(t)

        r = t.apply()
        assert r.successful()
        assert 42 == r.result

        traces = self.pop_traces()
        assert 1 == len(traces)
        assert 1 == len(traces[0])
        span = traces[0][0]

        self.assert_is_measured(span)
        assert span.error == 0
        assert span.name == "celery.run"
        assert span.resource == "tests.contrib.celery.test_integration.BaseTask"
        assert span.service == "celery-worker"
        assert span.get_tag("celery.id") == r.task_id
        assert span.get_tag("celery.action") == "run"
        assert span.get_tag("celery.state") == "SUCCESS"
        assert span.get_tag("component") == "celery"
        assert span.get_tag("span.kind") == "consumer"

    def test_class_task_exception(self):
        # it should catch exceptions in class based tasks
        class BaseTask(self.app.Task):
            def run(self):
                raise Exception("Task class is failing")

        t = BaseTask()
        # register the Task class if it's available (required in Celery 4.0+)
        register_task = getattr(self.app, "register_task", None)
        if register_task is not None:
            register_task(t)

        r = t.apply()
        assert r.failed()
        assert "Task class is failing" in r.traceback

        traces = self.pop_traces()
        assert 1 == len(traces)
        assert 1 == len(traces[0])
        span = traces[0][0]

        self.assert_is_measured(span)
        assert span.name == "celery.run"
        assert span.resource == "tests.contrib.celery.test_integration.BaseTask"
        assert span.service == "celery-worker"
        assert span.get_tag("celery.id") == r.task_id
        assert span.get_tag("celery.action") == "run"
        assert span.get_tag("celery.state") == "FAILURE"
        assert span.error == 1
        assert span.get_tag("component") == "celery"
        assert span.get_tag(ERROR_MSG) == "Task class is failing"
        assert "Traceback (most recent call last)" in span.get_tag("error.stack")
        assert "Task class is failing" in span.get_tag("error.stack")
        assert span.get_tag("span.kind") == "consumer"

    def test_class_task_exception_expected(self):
        # it should catch exceptions in class based tasks
        class BaseTask(self.app.Task):
            throws = (MyException,)

            def run(self):
                raise MyException("Task class is failing")

        t = BaseTask()
        # register the Task class if it's available (required in Celery 4.0+)
        register_task = getattr(self.app, "register_task", None)
        if register_task is not None:
            register_task(t)

        r = t.apply()
        assert r.failed()
        assert "Task class is failing" in r.traceback

        traces = self.pop_traces()
        assert 1 == len(traces)
        assert 1 == len(traces[0])
        span = traces[0][0]

        self.assert_is_measured(span)
        assert span.name == "celery.run"
        assert span.resource == "tests.contrib.celery.test_integration.BaseTask"
        assert span.service == "celery-worker"
        assert span.get_tag("celery.id") == r.task_id
        assert span.get_tag("celery.action") == "run"
        assert span.get_tag("celery.state") == "FAILURE"
        assert span.get_tag("component") == "celery"
        assert span.get_tag("span.kind") == "consumer"
        assert span.error == 0

    def test_task_chain_same_trace(self):
        @self.app.task(max_retries=1, default_retry_delay=1)
        def fn_b(user, force_logout=False):
            raise ValueError("Foo")

        self.celery_worker.reload()  # Reload after each task or we get an unregistered error

        @self.app.task(bind=True, max_retries=1, autoretry_for=(Exception,), default_retry_delay=1)
        def fn_a(self, user, force_logout=False):
            fn_b.apply_async(args=[user], kwargs={"force_logout": force_logout})
            raise ValueError("foo")

        self.celery_worker.reload()  # Reload after each task or we get an unregistered error

        traces = None
        try:
            with self.override_config("celery", dict(distributed_tracing=True)):
                t = fn_a.apply_async(args=["user"], kwargs={"force_logout": True})
                # We wait 10 seconds so all tasks finish.  While it'd be nice to block
                # until all tasks complete, celery doesn't offer an option. Using get()
                # causes a deadlock, since in test-mode we only have one worker.
                import time

                time.sleep(10)
                t.get()
        except Exception:
            pass

        traces = self.pop_traces()
        # The below tests we have 1 trace with 8 spans, which is the shape generated
        assert len(traces) > 0
        assert sum([1 for trace in traces for span in trace]) == 8
        trace_id = traces[0][0].trace_id
        assert all(trace_id == span.trace_id for trace in traces for span in trace)

    @mock.patch("kombu.messaging.Producer.publish", mock.Mock(side_effect=ValueError))
    def test_fn_task_apply_async_soft_exception(self):
        # If the underlying library runs into an exception that doesn't crash the app
        # while calling apply_async, we should still close the span even
        # if the closing signals didn't get called and mark the span as an error

        @self.app.task
        def fn_task_parameters(user, force_logout=False):
            return (user, force_logout)

        t = None
        try:
            t = fn_task_parameters.apply_async(args=["user"], kwargs={"force_logout": True})
        except ValueError:
            traces = self.pop_traces()
            assert 1 == len(traces)
            assert traces[0][0].name == "celery.apply"
            assert traces[0][0].resource == "tests.contrib.celery.test_integration.fn_task_parameters"
            assert traces[0][0].get_tag("celery.action") == "apply_async"
            assert traces[0][0].get_tag("component") == "celery"
            assert traces[0][0].get_tag("span.kind") == "producer"
            # Internal library errors get recorded on the span
            assert traces[0][0].error == 1
            assert traces[0][0].get_tag("error.type") == "builtins.ValueError"
            assert "ValueError" in traces[0][0].get_tag("error.stack")
            # apply_async runs into an internal error (ValueError) so nothing is returned to t
            assert t is None

    def test_shared_task(self):
        # Ensure Django Shared Task are supported
        @celery.shared_task
        def add(x, y):
            return x + y

        res = add.apply([2, 2])
        assert res.result == 4

        traces = self.pop_traces()
        assert 1 == len(traces)
        assert 1 == len(traces[0])
        span = traces[0][0]

        self.assert_is_measured(span)
        assert span.error == 0
        assert span.name == "celery.run"
        assert span.service == "celery-worker"
        assert span.resource == "tests.contrib.celery.test_integration.add"
        assert span.parent_id is None
        assert span.get_tag("celery.id") == res.task_id
        assert span.get_tag("celery.action") == "run"
        assert span.get_tag("celery.state") == "SUCCESS"
        assert span.get_tag("component") == "celery"
        assert span.get_tag("span.kind") == "consumer"

    def test_worker_service_name(self):
        @self.app.task
        def fn_task():
            return 42

        # Ensure worker service name can be changed via
        # configuration object
        with self.override_config("celery", dict(worker_service_name="worker-notify")):
            t = fn_task.apply()
            self.assertTrue(t.successful())
            self.assertEqual(42, t.result)

            traces = self.pop_traces()
            self.assertEqual(1, len(traces))
            self.assertEqual(1, len(traces[0]))
            span = traces[0][0]
            self.assertEqual(span.service, "worker-notify")

    def test_producer_service_name(self):
        @self.app.task
        def fn_task():
            return 42

        # Ensure producer service name can be changed via
        # configuration object
        with self.override_config("celery", dict(producer_service_name="task-queue", worker_service_name="task-queue")):
            t = fn_task.delay()
            assert t.get(timeout=self.ASYNC_GET_TIMEOUT) == 42

            traces = self.pop_traces()

            if self.ASYNC_USE_CELERY_FIXTURES:
                assert 2 == len(traces)
                assert 1 == len(traces[0])
                assert 1 == len(traces[1])
                async_span = traces[0][0]
                run_span = traces[1][0]
                assert async_span.service == "task-queue"
            else:
                assert 1 == len(traces)
                assert 1 == len(traces[0])
                run_span = traces[0][0]

            assert run_span.service == "task-queue"

    def test_trace_in_task(self):
        @self.app.task
        def fn_task():
            with self.tracer.trace("test"):
                return 42

        t = fn_task.delay()
        assert t.get(timeout=self.ASYNC_GET_TIMEOUT) == 42
        traces = self.pop_traces_until(expected_traces=2 if self.ASYNC_USE_CELERY_FIXTURES else 1)

        if self.ASYNC_USE_CELERY_FIXTURES:
            assert len(traces) == 2
            trace_map = {len(t): t for t in traces}
            assert 2 in trace_map
            assert 1 in trace_map

            apply_trace = trace_map[1]
            assert apply_trace[0].name == "celery.apply"
            run_trace = trace_map[2]
        else:
            run_trace = traces[0]

        assert run_trace[0].name == "celery.run"
        assert run_trace[1].name == "test"
        assert run_trace[1].parent_id == run_trace[0].span_id

    @pytest.mark.no_getattr_patch
    # this mark is added to prevent patching of getattr necessary for integration registry update
    # see: https://github.com/DataDog/dd-trace-py/pull/13215
    def test_beat_scheduler_tracing(self):
        @self.app.task
        def fn_task():
            return 42

        # Avoid the time to start the TelemetryWriter since this is a time-sensitive test:
        with override_global_config(dict(_telemetry_enabled=False)):
            target_task_run_count = 2
            run_time_seconds = 1.0

            self.app.conf.beat_schedule = {
                "mytestschedule": {
                    "task": "tests.contrib.celery.test_integration.fn_task",
                    "schedule": run_time_seconds / target_task_run_count,
                }
            }

            beat_service = celery.beat.EmbeddedService(self.app, thread=True)
            beat_service.start()

            traces = []
            deadline = time.monotonic() + self.ASYNC_GET_TIMEOUT
            while time.monotonic() < deadline:
                traces.extend(self.pop_traces())
                deep_traces_count = sum(trace[0].name == "celery.beat.tick" and len(trace) > 1 for trace in traces)
                if deep_traces_count >= target_task_run_count:
                    break
                sleep(0.1)

            beat_service.stop()

            actual_run_count = beat_service.service.get_scheduler().schedule["mytestschedule"].total_run_count
            traces.extend(self.pop_traces())
            assert len(traces) >= actual_run_count
            assert traces[0][0].name == "celery.beat.tick"

            # the following code verifies a trace structure in which every root span is either "celery.beat.tick" or
            # "celery.run".
            # some "celery.beat.tick" spans have no children, indicating that the beat scheduler checked for "due"
            # tasks and found none.
            # some "celery.beat.tick" spans have two children, "celery.beat.apply_entry" and "celery.apply".
            # "celery.beat.apply_entry" is celery.beat's wrapper around apply_async, which triggers "celery.apply"
            # and an asynchronous "celery.run" call.
            # these "deep traces" indicate tick() calls that found a "due" task and triggered it

            spans_counter = Counter()
            deep_traces_count = 0
            for trace in traces:
                span_name = trace[0].name
                spans_counter.update([span_name])
                if span_name == "celery.beat.tick" and len(trace) > 1:
                    deep_traces_count += 1
                    spans_counter.update([trace[1].name, trace[2].name])
                    assert trace[1].name == "celery.beat.apply_entry"
                    assert trace[2].name == "celery.apply"
            # the number of task runs that beat schedules in this test is unpredictable
            # luckily this test doesn't care about the specific number of runs as long as it's
            # sufficiently large to cover the number of invocations we expect
            assert deep_traces_count >= target_task_run_count
            assert deep_traces_count == spans_counter["celery.beat.apply_entry"]
            assert deep_traces_count == spans_counter["celery.apply"]
            # beat_service.stop() can happen any time during the beat thread's execution.
            # When by chance it happens between apply_entry() and run(), the run() span will be
            # omitted, resulting in one fewer span for run() than the other functions
            assert actual_run_count >= spans_counter["celery.run"]


class CeleryDistributedTracingIntegrationTask(CeleryBaseTestCase):
    """Distributed tracing is tricky to test for two reasons:

    1. We aren't running anything distributed at all in this test suite
    2. Celery doesn't run the `before_task_publish` signal we rely
       on when running in synchronous mode, e.g. using apply.
       https://github.com/celery/celery/issues/3864

    To get around #1, we inject our own new context in a prerun signal
    to simulate a distributed worker beginning with its own context
    (which does not match the parent context from the publisher).

    Hopefully if #2 is ever fixed we can more robustly test both of the
    signals we're using for distributed trace propagation. For now,
    this is only really testing the prerun part of the distributed tracing,
    and it needs to simulate the before_publish part. :(
    """

    def setUp(self):
        super().setUp()
        provider = self.tracer.context_provider
        provider.activate(Context(trace_id=12345, span_id=12345, sampling_priority=1))

    def tearDown(self):
        super().tearDown()

    # override instrumenting fixture to add prerrun signal for context setting
    @pytest.fixture(autouse=True)
    def instrument_celery(self):
        # Register our context-ruining signal before the normal ones so that
        # the "real" task_prerun signal starts with the new context
        celery.signals.task_prerun.connect(self.inject_new_context)

        # instrument Celery and create an app with Broker and Result backends
        patch()
        yield

        # remove instrumentation from Celery
        unpatch()

        celery.signals.task_prerun.disconnect(self.inject_new_context)

    def inject_new_context(self, *args, **kwargs):
        self.tracer.context_provider.activate(Context(trace_id=99999, span_id=99999, sampling_priority=1))

    def test_distributed_tracing_disabled(self):
        """This test is just making sure our signal hackery in this test class
        is working the way we expect it to.
        """

        @self.app.task
        def fn_task():
            return 42

        fn_task.apply()

        traces = self.pop_traces()
        assert len(traces) == 1
        span = traces[0][0]
        assert span.trace_id == 99999

    def test_distributed_tracing_propagation(self):
        @self.app.task
        def fn_task():
            return 42

        # This header manipulation is copying the work that should be done
        # by the before_publish signal. Rip it out if Celery ever fixes their bug.
        current_context = self.tracer.context_provider.active()
        headers = {}
        HTTPPropagator.inject(current_context, headers)

        with self.override_config("celery", dict(distributed_tracing=True)):
            fn_task.apply(headers=headers)

        traces = self.pop_traces()
        span = traces[0][0]
        assert span.trace_id == 12345

    def test_distributed_tracing_propagation_async(self):
        @self.app.task
        def fn_task():
            return 42

        # This header manipulation is copying the work that should be done
        # by the before_publish signal. Rip it out if Celery ever fixes their bug.
        current_context = self.tracer.context_provider.active()
        headers = {}
        HTTPPropagator.inject(current_context, headers)

        with self.override_config("celery", dict(distributed_tracing=True)):
            result = fn_task.apply_async(headers=headers)
            assert result.get(timeout=self.ASYNC_GET_TIMEOUT) == 42

        traces = self.pop_traces_until(expected_traces=2 if self.ASYNC_USE_CELERY_FIXTURES else 1)

        if self.ASYNC_USE_CELERY_FIXTURES:
            assert 2 == len(traces)
            assert 1 == len(traces[0])
            assert 1 == len(traces[1])
            async_span = traces[0][0]
            run_span = traces[1][0]
            assert async_span.trace_id == 12345
        else:
            assert 1 == len(traces)
            assert 1 == len(traces[0])
            run_span = traces[0][0]

        assert run_span.trace_id == 12345

    def _request_snapshot(self, request):
        span = self.tracer.current_span()
        return {
            "custom": (request.headers or {}).get("custom-header"),
            "nested": (request.headers or {}).get("nested-header"),
            "trace_id": span.trace_id if span else None,
        }

    def test_distributed_tracing_keeps_custom_headers(self):
        @self.app.task
        def fn_task():
            return self._request_snapshot(fn_task.request)

        with self.override_config("celery", dict(distributed_tracing=True)):
            result = fn_task.apply_async(headers={"custom-header": "value"}).get(timeout=self.ASYNC_GET_TIMEOUT)

        assert result["trace_id"] == 12345
        # Celery only exposes custom headers in request.headers since 5.3.
        assert result["custom"] == ("value" if _CELERY_DERIVES_REQUEST_HEADERS else None)

    def test_distributed_tracing_keeps_custom_headers_on_retry(self):
        @self.app.task
        def fn_task():
            if fn_task.request.retries == 0:
                raise fn_task.retry(countdown=0, max_retries=1)
            return self._request_snapshot(fn_task.request)

        with self.override_config("celery", dict(distributed_tracing=True)):
            result = fn_task.apply_async(headers={"custom-header": "value"}).get(timeout=self.ASYNC_GET_TIMEOUT)

        assert result["trace_id"] == 12345
        assert result["custom"] == ("value" if _CELERY_DERIVES_REQUEST_HEADERS else None)

    def test_distributed_tracing_with_existing_nested_headers(self):
        @self.app.task
        def fn_task():
            return self._request_snapshot(fn_task.request)

        with self.override_config("celery", dict(distributed_tracing=True)):
            result = fn_task.apply_async(headers={"headers": {"nested-header": "value"}}).get(
                timeout=self.ASYNC_GET_TIMEOUT
            )

        assert result["trace_id"] == 12345
        assert result["nested"] == "value"

    def test_thread_start_during_fork(self):
        """Test that celery workers get spawned without problems.

        Starting threads while celery is forking worker processes is likely to
        causes a SIGSEGV with python<=3.6. With this test we enable the
        runtime metrics worker thread and ensure that celery worker processes
        are spawned without issues.
        """
        assert forksafe._soft

        with (
            self.override_env(
                dict(
                    DD_RUNTIME_METRICS_INTERVAL="2",
                    DD_RUNTIME_METRICS_ENABLED="true",
                )
            ),
            tempfile.TemporaryFile() as worker_output,
        ):
            celery = subprocess.Popen(
                ["ddtrace-run", "celery", "worker"],
                stdout=worker_output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                sleep(5)
            finally:
                # Reap all workers before another test uses the default AMQP queue.
                terminate_process_group(celery)
            worker_output.seek(0)
            assert b"SIGSEGV" not in worker_output.read()

    def test_celery_beat_no_panic(self):
        """Test that celery worker with --beat option doesn't cause panics.

        When celery starts the beat scheduler, it closes file descriptors which
        can cause panics in the native writer if not properly handled. This test
        ensures that the native runtime is properly shut down before FDs are closed.
        """
        with self.override_env(
            dict(
                DD_RUNTIME_METRICS_ENABLED="true",
            )
        ):
            celery_proc = subprocess.Popen(
                ["ddtrace-run", "celery", "--app=tests.contrib.celery.tasks", "worker", "--beat", "--loglevel=info"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            sleep(5)
            celery_proc.terminate()
            try:
                output, stderr = celery_proc.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                os.killpg(celery_proc.pid, signal.SIGKILL)
                output, stderr = celery_proc.communicate()
                print(
                    "WARNING: celery beat process did not terminate within 60s.\n"
                    f"stdout: {output!r}\nstderr: {stderr!r}",
                    file=sys.stderr,
                )
            # Check for panics in the output
            full_output = output + stderr
            assert b"panic" not in full_output.lower(), (
                f"Found panic in celery beat output:\nstdout:\n{output}\nstderr:\n{stderr}"
            )

    def test_celery_beat_keeps_sockets_after_closing_fds(self):
        """Test that the native runtime does not use stale fds in the beat process.

        The beat process rebuilds the native runtime before celery closes its file descriptors.
        Sockets opened afterwards reuse those numbers and must not be touched by the runtime.
        """
        import tempfile
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            celery_proc = subprocess.Popen(
                [
                    "ddtrace-run",
                    "celery",
                    "--app=tests.contrib.celery.beat_fds_app",
                    "worker",
                    "--beat",
                    "--schedule=" + os.path.join(tmp, "celerybeat-schedule"),
                    "--loglevel=info",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            lines = []
            done = threading.Event()

            def _read():
                for line in celery_proc.stdout:
                    lines.append(line)
                    if b"BEAT_FDS_" in line:
                        done.set()
                done.set()

            reader = threading.Thread(target=_read, daemon=True)
            reader.start()
            try:
                done.wait(timeout=60)
            finally:
                try:
                    os.killpg(celery_proc.pid, signal.SIGTERM)
                    celery_proc.wait(timeout=30)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    pass
                # Descendants that outlive the worker would keep the pipe open.
                try:
                    os.killpg(celery_proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                celery_proc.wait()
                reader.join(timeout=10)
                celery_proc.stdout.close()
                reader.join(timeout=10)
                assert not reader.is_alive()
        output = b"".join(lines)
        assert b"BEAT_FDS_OK" in output, output
        assert b"panic" not in output.lower(), output


# NB the default global service name below is the inferred subprocess working directory name, which
# the subprocess marker creates as `ddtrace_subprocess_dir` (DEFAULT_DDTRACE_SUBPROCESS_TEST_SERVICE_NAME).
@pytest.mark.subprocess(ddtrace_run=True, parametrize={"DD_TRACE_SPAN_ATTRIBUTE_SCHEMA": ["v0", "v1"]})
def test_worker_schematized_service_name():
    import os

    import celery

    from ddtrace.contrib.internal.celery.patch import patch
    from ddtrace.trace import tracer
    from tests.utils import DummyWriter

    # In v1, integration service names are removed in favor of the global service (here the inferred name).
    v1 = os.environ["DD_TRACE_SPAN_ATTRIBUTE_SCHEMA"] == "v1"
    expected = "ddtrace_subprocess_dir" if v1 else "celery-worker"

    patch()
    tracer._span_aggregator.writer = DummyWriter()

    app = celery.Celery("test_app", broker="memory://")
    app.conf.CELERY_ALWAYS_EAGER = True

    @app.task
    def fn_task():
        return 42

    fn_task.apply()
    spans = tracer._span_aggregator.writer.pop()
    assert len(spans) == 1, spans
    assert spans[0].name == "celery.run", spans[0].name
    assert spans[0].service == expected, (spans[0].service, expected)


@pytest.mark.subprocess(ddtrace_run=True, timeout=30, parametrize={"DD_TRACE_SPAN_ATTRIBUTE_SCHEMA": ["v0", "v1"]})
def test_producer_schematized_service_name():
    import os

    import celery

    from ddtrace.contrib.internal.celery.patch import patch
    from ddtrace.trace import tracer
    from tests.utils import DummyWriter

    v1 = os.environ["DD_TRACE_SPAN_ATTRIBUTE_SCHEMA"] == "v1"
    expected = "ddtrace_subprocess_dir" if v1 else "celery-producer"

    patch()
    tracer._span_aggregator.writer = DummyWriter()

    # No eager mode: apply_async publishes to the in-memory broker, emitting the producer span.
    app = celery.Celery("test_app", broker="memory://")

    @app.task
    def fn_task():
        return 42

    fn_task.apply_async()
    spans = tracer._span_aggregator.writer.pop()
    producer_spans = [s for s in spans if s.name == "celery.apply"]
    assert len(producer_spans) == 1, spans
    assert producer_spans[0].service == expected, (producer_spans[0].service, expected)


@pytest.mark.subprocess(
    ddtrace_run=True,
    env={"DD_SERVICE": "mysvc"},
    parametrize={"DD_TRACE_SPAN_ATTRIBUTE_SCHEMA": ["v0", "v1"]},
)
def test_worker_schematized_service_name_with_dd_service():
    import celery

    from ddtrace.contrib.internal.celery.patch import patch
    from ddtrace.trace import tracer
    from tests.utils import DummyWriter

    # With DD_SERVICE set, the worker span adopts the global service in both v0 and v1.
    patch()
    tracer._span_aggregator.writer = DummyWriter()

    app = celery.Celery("test_app", broker="memory://")
    app.conf.CELERY_ALWAYS_EAGER = True

    @app.task
    def fn_task():
        return 42

    fn_task.apply()
    spans = tracer._span_aggregator.writer.pop()
    assert len(spans) == 1, spans
    assert spans[0].service == "mysvc", spans[0].service


@pytest.mark.subprocess(
    ddtrace_run=True,
    env={"DD_CELERY_WORKER_SERVICE": "custom"},
    parametrize={"DD_TRACE_SPAN_ATTRIBUTE_SCHEMA": ["v0", "v1"]},
)
def test_worker_custom_service_name_schematized():
    import os

    import celery

    from ddtrace.contrib.internal.celery.patch import patch
    from ddtrace.trace import tracer
    from tests.utils import DummyWriter

    # In v0 the DD_CELERY_WORKER_SERVICE override wins; in v1 integration service names are dropped
    # in favor of the global service, so "custom" is ignored.
    v1 = os.environ["DD_TRACE_SPAN_ATTRIBUTE_SCHEMA"] == "v1"
    expected = "ddtrace_subprocess_dir" if v1 else "custom"

    patch()
    tracer._span_aggregator.writer = DummyWriter()

    app = celery.Celery("test_app", broker="memory://")
    app.conf.CELERY_ALWAYS_EAGER = True

    @app.task
    def fn_task():
        return 42

    fn_task.apply()
    spans = tracer._span_aggregator.writer.pop()
    assert len(spans) == 1, spans
    assert spans[0].service == expected, (spans[0].service, expected)


@pytest.mark.parametrize("distributed_tracing_enabled", [True, False])
@pytest.mark.snapshot(
    ignores=[
        "meta.tracestate",
        "meta.celery.id",
        "meta.celery.correlation_id",
        "meta.celery.hostname",
        "meta.celery.reply_to",
        "meta.celery.delivery_info.redelivered",  # None on celery 5.2, "False" on newer releases
    ]
)
def test_distributed_tracing_propagation_no_producer_span(
    ddtrace_run_python_code_in_subprocess, distributed_tracing_enabled
):
    """Snapshot: one trace across producer and worker when send_task is used without registering the task locally."""
    producer_code = f"""
import os
import sys
from celery import Celery
from ddtrace import tracer

celery_app = Celery()

with tracer.trace("mock.request") as span:
    result = celery_app.send_task("consumer.is_single_trace", args=(span.trace_id,))
    is_single_trace = result.get(timeout=5)
    if {distributed_tracing_enabled}:
        assert is_single_trace
    else:
        assert not is_single_trace
sys.exit(0)
"""

    consumer_code = """
import os
from celery import Celery
from ddtrace import tracer

celery_app = Celery("consumer")

@celery_app.task
def is_single_trace(trace_id):
    span = tracer.current_span()
    assert span is not None
    return span.trace_id == trace_id

celery_app.worker_main(["worker", "--loglevel=info"])
"""

    env = os.environ.copy()
    env["CELERY_BROKER_URL"] = BROKER_URL
    env["CELERY_RESULT_BACKEND"] = BACKEND_URL
    env["DD_CELERY_DISTRIBUTED_TRACING"] = str(distributed_tracing_enabled)
    # Disable Redis to reduce noise in the snapshot file
    env["DD_TRACE_REDIS_ENABLED"] = "false"

    worker_process = subprocess.Popen(
        ["ddtrace-run", sys.executable, "-c", consumer_code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        preexec_fn=os.setsid if os.name != "nt" else None,
        close_fds=True,
    )
    try:
        # Wait for the worker to be ready instead of a fixed sleep to avoid flakiness on slow CI machines.
        # app.control.inspect().active() returns a dict when at least one worker is connected, None otherwise.
        _inspect_app = celery.Celery(broker=BROKER_URL, backend=BACKEND_URL)
        max_wait = 15
        waited = 0
        while _inspect_app.control.inspect(timeout=1).active() is None and waited < max_wait:
            time.sleep(0.5)
            waited += 0.5
        _, stderr, status, _ = ddtrace_run_python_code_in_subprocess(producer_code, env=env, timeout=30)
        assert status == 0, stderr.decode() if stderr else "producer failed"
    finally:
        try:
            worker_process.terminate()
            worker_process.wait(timeout=5)
        except Exception:
            worker_process.kill()

from contextlib import contextmanager
import socket
import time
from uuid import uuid4

from celery import Celery
from celery.contrib.testing.worker import start_worker
from kombu import Exchange
from kombu import Queue
import pytest

from ddtrace.contrib.internal.celery.patch import patch
from ddtrace.contrib.internal.celery.patch import unpatch
from tests.utils import TracerSpanContainer

from .base import AMQP_BROKER_URL
from .base import BACKEND_URL
from .base import BROKER_URL


redis_celery_app = Celery(
    "mul_celery",
    broker=BROKER_URL,
    backend=BACKEND_URL,
)


@redis_celery_app.task
def multiply(x, y):
    return x * y


@contextmanager
def _worker(app, **kwargs):
    error = None
    try:
        with start_worker(app, **kwargs):
            try:
                yield
            except Exception as e:
                error = e
    except Exception as shutdown_error:
        if error is None:
            raise
        raise error from shutdown_error
    if error is not None:
        raise error


@pytest.fixture(autouse=False)
def instrument_celery():
    # Instrument Celery and create an app with Broker and Result backends
    patch()
    yield
    # Remove instrumentation from Celery
    unpatch()


@pytest.fixture(scope="session")
def celery_config():
    return {"broker_url": BROKER_URL}


@pytest.fixture(autouse=False)
def traced_redis_celery_app(instrument_celery, tracer):
    yield redis_celery_app


@pytest.fixture(autouse=False)
def traced_amqp_celery_app(instrument_celery, tracer):
    # Other tests start workers on the broker's default queue. Give each
    # attempt its own queue so those workers cannot consume this test's task.
    queue_name = f"ddtrace-test-tagging-{uuid4().hex}"
    exchange = Exchange(queue_name, auto_delete=True, durable=False)
    queue = Queue(queue_name, exchange, routing_key=queue_name, auto_delete=True, durable=False)
    with Celery("add_celery", broker=AMQP_BROKER_URL, backend=BACKEND_URL, set_as_current=False) as app:
        app.conf.update(task_default_queue=queue_name, task_queues=(queue,))

        @app.task(name="tests.contrib.celery.test_tagging.add", shared=False)
        def add(x, y):
            return x + y

        yield app


def test_redis_task(traced_redis_celery_app, tracer):
    with _worker(
        traced_redis_celery_app,
        pool="solo",
        loglevel="info",
        perform_ping_check=False,
        shutdown_timeout=30,
    ):
        t = multiply.delay(4, 4)
        assert t.get(timeout=2) == 16
        assert_traces(tracer, "multiply", t, 6379)


def test_amqp_task(instrument_celery, traced_amqp_celery_app, tracer):
    app = traced_amqp_celery_app
    with _worker(
        app,
        pool="solo",
        loglevel="info",
        perform_ping_check=False,
        shutdown_timeout=15,
    ):
        t = app.tasks["tests.contrib.celery.test_tagging.add"].delay(4, 4)
        assert t.get(timeout=10) == 8
        assert_traces(tracer, "add", t, 5672, routing_key=app.conf.task_default_queue)


def _wait_for_traces(tracer, expected_traces, timeout=10.0, interval=0.1):
    container = TracerSpanContainer(tracer)
    deadline = time.monotonic() + timeout
    traces = []
    while time.monotonic() < deadline:
        traces.extend(container.pop_traces())
        if len(traces) >= expected_traces:
            break
        time.sleep(interval)
    traces.extend(container.pop_traces())
    return traces


def assert_traces(tracer, task_name, task, port, routing_key="celery"):
    traces = _wait_for_traces(tracer, expected_traces=2)

    assert 2 == len(traces)
    assert 1 == len(traces[0])
    assert 1 == len(traces[1])
    spans_by_name = {trace[0].name: trace[0] for trace in traces}
    assert set(spans_by_name) == {"celery.apply", "celery.run"}
    async_span = spans_by_name["celery.apply"]
    run_span = spans_by_name["celery.run"]

    assert async_span.error == 0
    assert async_span.name == "celery.apply"
    assert async_span.resource == f"tests.contrib.celery.test_tagging.{task_name}"
    assert async_span.service == "celery-producer"
    assert async_span.get_tag("celery.id") == task.task_id
    assert async_span.get_tag("celery.action") == "apply_async"
    assert async_span.get_tag("celery.routing_key") == routing_key
    assert async_span.get_tag("component") == "celery"
    assert async_span.get_tag("span.kind") == "producer"
    assert async_span.get_tag("out.host") == "127.0.0.1"
    assert async_span.get_metric("network.destination.port") == port

    assert run_span.error == 0
    assert run_span.name == "celery.run"
    assert run_span.resource == f"tests.contrib.celery.test_tagging.{task_name}"
    assert run_span.service == "celery-worker"
    assert run_span.get_tag("celery.id") == task.task_id
    assert run_span.get_tag("celery.action") == "run"
    assert run_span.get_tag("component") == "celery"
    assert run_span.get_tag("span.kind") == "consumer"
    assert socket.gethostname() in run_span.get_tag("celery.hostname")


@pytest.fixture(autouse=False)
def list_broker_celery_app(instrument_celery, tracer):
    app = Celery("list_broker_celery", broker=BROKER_URL, backend=BACKEND_URL)
    # Set the broker URL to a list where the first URL is used for parsing
    app.conf.broker_url = [BROKER_URL, "memory://"]

    @app.task(name="tests.contrib.celery.test_tagging.subtract")
    def subtract(x, y):
        return x - y

    patch()
    yield app
    unpatch()


def test_list_broker_urls(list_broker_celery_app, tracer):
    """
    Test that when the broker URL is provided as a list,
    the instrumentation correctly parses the first URL in the list.
    """

    with _worker(
        list_broker_celery_app,
        pool="solo",
        loglevel="info",
        perform_ping_check=False,
        shutdown_timeout=30,
    ):
        t = list_broker_celery_app.tasks["tests.contrib.celery.test_tagging.subtract"].delay(10, 3)
        assert t.get(timeout=2) == 7
        assert_traces(tracer, "subtract", t, 6379)

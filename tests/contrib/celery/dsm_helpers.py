import json
import os
import threading
import time

from celery import Celery
from celery import signals
from celery.contrib.testing.worker import start_worker
from kombu import Exchange
from kombu import Queue

from ddtrace.contrib.celery import patch_app
from ddtrace.contrib.internal.celery.patch import patch as patch_celery
from ddtrace.contrib.internal.kombu.patch import patch as patch_kombu
from ddtrace.internal.datastreams import data_streams_processor
from tests.contrib.celery.base import AMQP_BROKER_URL
from tests.contrib.celery.base import BROKER_URL as REDIS_BROKER_URL


BROKER_URLS = {"redis": REDIS_BROKER_URL, "rabbitmq": AMQP_BROKER_URL}
QUEUE = "dsm-celery-tasks"
NEXT_QUEUE = "dsm-celery-next-tasks"
ROUTED_EXCHANGE = "dsm-celery-orders"
ROUTED_QUEUE = "dsm-celery-orders-queue"
ROUTING_KEY = "orders.created"


def stub_agent_upload():
    processor = data_streams_processor()
    if processor is not None:
        processor._flush_stats_with_backoff = lambda payload: None


def pathway_stats():
    stats = {}
    for bucket in data_streams_processor()._buckets.values():
        for key, value in bucket.pathway_stats.items():
            stats[key] = value
    return stats


def checkpoints(direction):
    return [(tags, h, parent) for (tags, h, parent) in pathway_stats() if f"direction:{direction}" in tags.split(",")]


def broker_from_env():
    broker_type = os.environ["DSM_TEST_BROKER"]
    return broker_type, BROKER_URLS[broker_type]


def _wait_for_task_runs(count):
    runs = threading.Semaphore(0)

    def mark_task_ran(**kwargs):
        runs.release()

    signals.task_postrun.connect(mark_task_ran, weak=False)

    def wait():
        for _ in range(count):
            assert runs.acquire(timeout=30), pathway_stats()

    return wait


def _dsm_app(broker_url):
    stub_agent_upload()
    patch_celery()
    app = Celery("dsm_celery", broker=broker_url)
    app.conf.task_default_queue = QUEUE
    app.conf.broker_connection_retry_on_startup = True
    return app


def run_chain(broker_url):
    app = _dsm_app(broker_url)

    @app.task(name="dsm_celery.first", queue=QUEUE)
    def first():
        return 1

    @app.task(name="dsm_celery.second", queue=NEXT_QUEUE)
    def second(value):
        return value

    wait = _wait_for_task_runs(2)
    with start_worker(app, pool="solo", perform_ping_check=False, shutdown_timeout=30, queues=[QUEUE, NEXT_QUEUE]):
        (first.s() | second.s()).delay()
        wait()


def run_retried_task(broker_url):
    app = _dsm_app(broker_url)

    @app.task(name="dsm_celery.retried", bind=True, max_retries=1)
    def retried(self):
        if self.request.retries == 0:
            raise self.retry(countdown=0)

    wait = _wait_for_task_runs(2)
    with start_worker(app, pool="solo", perform_ping_check=False, shutdown_timeout=30):
        retried.delay()
        wait()


def run_task_with_countdown(broker_url):
    app = _dsm_app(broker_url)

    @app.task(name="dsm_celery.delayed")
    def delayed():
        return 1

    wait = _wait_for_task_runs(1)
    with start_worker(app, pool="solo", perform_ping_check=False, shutdown_timeout=30):
        delayed.apply_async(countdown=1)
        wait()


def run_prefork_forwarder(broker_url, report_path):
    app = _dsm_app(broker_url)

    @app.task(name="dsm_celery.next", queue=NEXT_QUEUE, ignore_result=True)
    def next_task():
        return 1

    @app.task(name="dsm_celery.forward", queue=QUEUE, ignore_result=True)
    def forward():
        next_task.delay()
        report = {"pid": os.getpid(), "in": checkpoints("in"), "out": checkpoints("out")}
        with open(f"{report_path}.tmp", "w") as report_file:
            json.dump(report, report_file)
        os.replace(f"{report_path}.tmp", report_path)

    with start_worker(
        app, pool="prefork", concurrency=1, perform_ping_check=False, shutdown_timeout=30, queues=[QUEUE]
    ):
        forward.delay()
        deadline = time.monotonic() + 30
        while not os.path.exists(report_path):
            assert time.monotonic() < deadline, pathway_stats()
            time.sleep(0.05)
    with open(report_path) as report_file:
        return json.load(report_file)


def _capture_publish_and_run():
    published_headers = {}
    task_ran = threading.Event()

    def capture_headers(headers=None, **kwargs):
        published_headers.update(headers or {})

    def mark_task_ran(**kwargs):
        task_ran.set()

    signals.before_task_publish.connect(capture_headers, weak=False)
    signals.task_postrun.connect(mark_task_ran, weak=False)
    return published_headers, task_ran


def run_one_task(broker_url, with_kombu=False, task_protocol=None, args=(2, 3), patch_app_only=False):
    stub_agent_upload()
    if not patch_app_only:
        patch_celery()
    if with_kombu:
        patch_kombu()

    app = Celery("dsm_celery", broker=broker_url)
    if patch_app_only:
        patch_app(app)
    app.conf.task_default_queue = QUEUE
    app.conf.broker_connection_retry_on_startup = True
    if task_protocol is not None:
        app.conf.task_protocol = task_protocol

    @app.task(name="dsm_celery.add")
    def add(*values):
        return len(values)

    published_headers, task_ran = _capture_publish_and_run()

    with start_worker(app, pool="solo", perform_ping_check=False, shutdown_timeout=30):
        add.delay(*args)
        assert task_ran.wait(timeout=30)
    return published_headers


def run_task_sent_by_name_with_routing_key(broker_url, with_kombu=False):
    stub_agent_upload()
    patch_celery()
    if with_kombu:
        patch_kombu()

    worker_app = Celery("dsm_celery_worker", broker=broker_url)
    worker_app.conf.broker_connection_retry_on_startup = True
    worker_app.conf.task_queues = [
        Queue(ROUTED_QUEUE, Exchange(ROUTED_EXCHANGE, type="direct"), routing_key=ROUTING_KEY)
    ]
    worker_app.conf.task_default_queue = ROUTED_QUEUE

    @worker_app.task(name="dsm_celery.create_order", shared=False)
    def create_order(order_id):
        return order_id

    producer_app = Celery("dsm_celery_producer", broker=broker_url)
    producer_app.conf.broker_connection_retry_on_startup = True

    _, task_ran = _capture_publish_and_run()

    with start_worker(worker_app, pool="solo", perform_ping_check=False, shutdown_timeout=30):
        producer_app.set_current()
        assert "dsm_celery.create_order" not in producer_app.tasks
        producer_app.send_task("dsm_celery.create_order", args=(1,), exchange=ROUTED_EXCHANGE, routing_key=ROUTING_KEY)
        assert task_ran.wait(timeout=30)


def assert_linked_edge(broker_type):
    outs = [c for c in checkpoints("out") if f"topic:{QUEUE}" in c[0].split(",")]
    ins = checkpoints("in")
    expected_tags = f"topic:{QUEUE},type:{broker_type}"
    assert [c[0] for c in outs] == [f"direction:out,{expected_tags}"], pathway_stats()
    assert [c[0] for c in ins] == [f"direction:in,{expected_tags}"], pathway_stats()
    assert ins[0][2] == outs[0][1], pathway_stats()
    for key in (outs[0], ins[0]):
        assert pathway_stats()[key].full_pathway_latency.count == 1, pathway_stats()
    assert all(c[0] == f"direction:out,{expected_tags}" for c in checkpoints("out")), pathway_stats()


def assert_pathway(broker_type, hops):
    remaining = list(pathway_stats())
    parent_hash = 0
    for direction, topic in hops:
        tags = f"direction:{direction},topic:{topic},type:{broker_type}"
        (hop,) = [c for c in remaining if c[0] == tags and c[2] == parent_hash]
        remaining.remove(hop)
        parent_hash = hop[1]
    assert not remaining, pathway_stats()

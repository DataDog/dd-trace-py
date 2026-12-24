import pytest


DSM_ENV = {"DD_DATA_STREAMS_ENABLED": "true", "_DD_TRACE_STATS_WRITER_INTERVAL": "1000"}
BROKERS = {"DSM_TEST_BROKER": ["redis", "rabbitmq"]}


@pytest.mark.subprocess(env=DSM_ENV, err=None, parametrize=BROKERS)
def test_task_produce_and_consume_checkpoints_are_linked():
    from tests.contrib.celery.dsm_helpers import assert_linked_edge
    from tests.contrib.celery.dsm_helpers import broker_from_env
    from tests.contrib.celery.dsm_helpers import run_one_task

    broker_type, broker_url = broker_from_env()
    headers = run_one_task(broker_url)

    assert "dd-pathway-ctx-base64" in headers
    assert_linked_edge(broker_type)


@pytest.mark.subprocess(env=DSM_ENV, err=None, parametrize=BROKERS)
def test_protocol_1_task_checkpoints_are_linked():
    from tests.contrib.celery.dsm_helpers import assert_linked_edge
    from tests.contrib.celery.dsm_helpers import broker_from_env
    from tests.contrib.celery.dsm_helpers import run_one_task

    broker_type, broker_url = broker_from_env()
    headers = run_one_task(broker_url, task_protocol=1)

    assert "dd-pathway-ctx-base64" in headers
    assert_linked_edge(broker_type)


@pytest.mark.subprocess(
    env=DSM_ENV,
    err=None,
    parametrize={**BROKERS, "DSM_TEST_PROTOCOL": ["1", "2"], "DSM_TEST_PATCH_APP_ONLY": ["true", "false"]},
)
def test_task_with_kombu_patched_sets_one_produce_checkpoint():
    import os

    from tests.contrib.celery.dsm_helpers import assert_linked_edge
    from tests.contrib.celery.dsm_helpers import broker_from_env
    from tests.contrib.celery.dsm_helpers import checkpoints
    from tests.contrib.celery.dsm_helpers import run_one_task

    broker_type, broker_url = broker_from_env()
    run_one_task(
        broker_url,
        with_kombu=True,
        task_protocol=int(os.environ["DSM_TEST_PROTOCOL"]),
        patch_app_only=os.environ["DSM_TEST_PATCH_APP_ONLY"] == "true",
    )

    assert_linked_edge(broker_type)
    for tags, _, _ in checkpoints("out"):
        assert "exchange:celeryev" not in tags
        assert "pidbox" not in tags


@pytest.mark.subprocess(env=DSM_ENV, err=None, parametrize={**BROKERS, "DSM_TEST_KOMBU": ["true", "false"]})
def test_task_sent_by_name_with_routing_key_has_same_topic_on_both_sides():
    import os

    from tests.contrib.celery.dsm_helpers import ROUTING_KEY
    from tests.contrib.celery.dsm_helpers import broker_from_env
    from tests.contrib.celery.dsm_helpers import checkpoints
    from tests.contrib.celery.dsm_helpers import pathway_stats
    from tests.contrib.celery.dsm_helpers import run_task_sent_by_name_with_routing_key

    broker_type, broker_url = broker_from_env()
    run_task_sent_by_name_with_routing_key(broker_url, with_kombu=os.environ["DSM_TEST_KOMBU"] == "true")

    expected_tags = f"topic:{ROUTING_KEY},type:{broker_type}"
    outs = checkpoints("out")
    ins = checkpoints("in")
    assert [c[0] for c in outs] == [f"direction:out,{expected_tags}"], pathway_stats()
    assert [c[0] for c in ins] == [f"direction:in,{expected_tags}"], pathway_stats()
    assert ins[0][2] == outs[0][1], pathway_stats()


@pytest.mark.subprocess(env=DSM_ENV, err=None, parametrize=BROKERS)
def test_prefork_child_links_consume_and_forwarded_task():
    import os
    import tempfile

    from tests.contrib.celery.dsm_helpers import NEXT_QUEUE
    from tests.contrib.celery.dsm_helpers import QUEUE
    from tests.contrib.celery.dsm_helpers import broker_from_env
    from tests.contrib.celery.dsm_helpers import checkpoints
    from tests.contrib.celery.dsm_helpers import run_prefork_forwarder

    broker_type, broker_url = broker_from_env()
    with tempfile.TemporaryDirectory() as directory:
        child = run_prefork_forwarder(broker_url, os.path.join(directory, "report.json"))

    assert child["pid"] != os.getpid()
    ((produce_tags, produce_hash, _),) = checkpoints("out")
    assert produce_tags == f"direction:out,topic:{QUEUE},type:{broker_type}"
    assert checkpoints("in") == []

    ((consume_tags, consume_hash, consume_parent),) = child["in"]
    assert consume_tags == f"direction:in,topic:{QUEUE},type:{broker_type}"
    assert consume_parent == produce_hash

    forwarded = [c for c in child["out"] if f"topic:{NEXT_QUEUE}" in c[0].split(",")]
    ((_, _, forward_parent),) = forwarded
    assert forward_parent == consume_hash


@pytest.mark.subprocess(env=DSM_ENV, err=None, parametrize=BROKERS)
def test_chained_tasks_form_one_pathway():
    from tests.contrib.celery.dsm_helpers import NEXT_QUEUE
    from tests.contrib.celery.dsm_helpers import QUEUE
    from tests.contrib.celery.dsm_helpers import assert_pathway
    from tests.contrib.celery.dsm_helpers import broker_from_env
    from tests.contrib.celery.dsm_helpers import run_chain

    broker_type, broker_url = broker_from_env()
    run_chain(broker_url)

    assert_pathway(broker_type, [("out", QUEUE), ("in", QUEUE), ("out", NEXT_QUEUE), ("in", NEXT_QUEUE)])


@pytest.mark.subprocess(env=DSM_ENV, err=None, parametrize=BROKERS)
def test_retried_task_continues_the_pathway():
    from tests.contrib.celery.dsm_helpers import QUEUE
    from tests.contrib.celery.dsm_helpers import assert_pathway
    from tests.contrib.celery.dsm_helpers import broker_from_env
    from tests.contrib.celery.dsm_helpers import run_retried_task

    broker_type, broker_url = broker_from_env()
    run_retried_task(broker_url)

    assert_pathway(broker_type, [("out", QUEUE), ("in", QUEUE), ("out", QUEUE), ("in", QUEUE)])


@pytest.mark.subprocess(env=DSM_ENV, err=None, parametrize=BROKERS)
def test_task_with_countdown_checkpoints_are_linked():
    from tests.contrib.celery.dsm_helpers import assert_linked_edge
    from tests.contrib.celery.dsm_helpers import broker_from_env
    from tests.contrib.celery.dsm_helpers import run_task_with_countdown

    broker_type, broker_url = broker_from_env()
    run_task_with_countdown(broker_url)

    assert_linked_edge(broker_type)


@pytest.mark.subprocess(env=DSM_ENV, err=None)
def test_kombu_skips_control_exchanges():
    from unittest import mock

    from ddtrace.internal.datastreams import data_streams_processor
    from ddtrace.internal.datastreams.kombu import handle_kombu_consume
    from ddtrace.internal.datastreams.kombu import handle_kombu_produce
    from tests.contrib.celery.dsm_helpers import stub_agent_upload

    stub_agent_upload()

    def produce(exchange):
        handle_kombu_produce([b"{}", 0, "application/json", "utf-8", {}, {}, "", False, False, exchange], {}, None)

    for exchange in ("celeryev", "celery.pidbox", "reply.celery.pidbox"):
        produce(exchange)
        message = mock.Mock(delivery_info={"exchange": exchange, "routing_key": ""}, headers={}, body=b"{}")
        handle_kombu_consume(mock.Mock(queues=[]), message, None)
    assert not data_streams_processor()._buckets

    produce("orders")
    assert data_streams_processor()._buckets


@pytest.mark.subprocess(env=DSM_ENV, err=None)
def test_kombu_skips_only_messages_celery_checkpointed():
    from unittest import mock

    from celery import Celery

    from ddtrace.contrib.internal.celery.patch import patch
    from ddtrace.internal import core
    from ddtrace.internal.datastreams.celery import dsm_celery_task_publish
    from ddtrace.internal.datastreams.kombu import handle_kombu_produce
    from tests.contrib.celery.dsm_helpers import checkpoints
    from tests.contrib.celery.dsm_helpers import stub_agent_upload

    stub_agent_upload()
    patch()
    app = Celery("dsm_dedup", broker="redis://localhost:6379/0")

    def celery_publish(headers, routing_key):
        dsm_celery_task_publish(app, {"headers": headers, "routing_key": routing_key, "body": ((), {}, {})}, None)
        return next(c[1] for c in checkpoints("out") if f"topic:{routing_key}" in c[0].split(","))

    def kombu_publish(headers, routing_key):
        span = mock.Mock()
        handle_kombu_produce(
            [b"{}", 0, "application/json", "utf-8", headers, {}, routing_key, False, False, ""], {}, span
        )
        return span

    outer = {"id": "outer"}
    inner = {"id": "inner"}
    with core.context_with_data("outer"):
        outer_hash = celery_publish(outer, "outer")
        with core.context_with_data("inner"):
            inner_hash = celery_publish(inner, "inner")
            inner_span = kombu_publish(dict(inner), "inner")
        outer_span = kombu_publish(outer, "outer")
        retry_span = kombu_publish(outer, "outer")
        assert len(checkpoints("out")) == 2

        kombu_publish({"id": "raw"}, "raw")
        assert len(checkpoints("out")) == 3

    inner_span._set_attribute.assert_called_once_with("pathway.hash", str(inner_hash))
    outer_span._set_attribute.assert_called_once_with("pathway.hash", str(outer_hash))
    retry_span._set_attribute.assert_called_once_with("pathway.hash", str(outer_hash))

    kombu_publish(outer, "outer")
    assert len(checkpoints("out")) == 4


def test_body_size_counts_positional_and_keyword_arguments():
    from ddtrace.internal.datastreams.celery import _body_size

    argument = "x" * 1024
    protocol_2 = ((argument, b"abc"), {"key": "value"}, {"callbacks": None})
    protocol_1 = {"task": "add", "id": "1", "args": [argument, b"abc"], "kwargs": {"key": "value"}}

    assert _body_size(protocol_2) == 1024 + 3 + 3 + 5
    assert _body_size(protocol_1) == 1024 + 3 + 3 + 5
    assert _body_size(b"raw") == 3


@pytest.mark.subprocess(env=DSM_ENV, err=None, parametrize={**BROKERS, "DSM_TEST_PROTOCOL": ["1", "2"]})
def test_payload_size_is_the_task_arguments_on_both_sides():
    import os

    from ddtrace.internal.datastreams.processor import DataStreamsCtx
    from tests.contrib.celery.dsm_helpers import broker_from_env
    from tests.contrib.celery.dsm_helpers import run_one_task

    recorded = []
    original = DataStreamsCtx.set_checkpoint

    def set_checkpoint(self, tags, *args, **kwargs):
        recorded.append((tags[0], kwargs.get("payload_size", 0)))
        return original(self, tags, *args, **kwargs)

    DataStreamsCtx.set_checkpoint = set_checkpoint
    _, broker_url = broker_from_env()
    headers = run_one_task(broker_url, args=("x" * 1000, "y"), task_protocol=int(os.environ["DSM_TEST_PROTOCOL"]))

    expected = 1001 + len("dd-pathway-ctx-base64") + len(headers["dd-pathway-ctx-base64"])
    assert recorded == [("direction:out", expected), ("direction:in", expected)]


@pytest.mark.subprocess(env={"DD_DATA_STREAMS_ENABLED": "false"}, err=None)
def test_no_checkpoints_without_data_streams():
    from ddtrace.internal.datastreams import data_streams_processor
    from tests.contrib.celery.base import BROKER_URL
    from tests.contrib.celery.dsm_helpers import run_one_task

    headers = run_one_task(BROKER_URL)

    assert "dd-pathway-ctx-base64" not in headers
    assert data_streams_processor() is None


@pytest.mark.parametrize(
    "conf,expected",
    [
        ({"broker_url": "amqp://guest@localhost//"}, "rabbitmq"),
        ({"broker_url": "pyamqp://guest@localhost//"}, "rabbitmq"),
        ({"broker_url": "redis://localhost:6379/0"}, "redis"),
        ({"broker_url": "rediss://localhost:6379/0"}, "redis"),
        ({"broker_url": "redis+socket:///tmp/redis.sock"}, "redis"),
        ({"broker_url": ["redis://a:6379/0", "redis://b:6379/0"]}, "redis"),
        ({"broker_url": "sentinel://s1:26379;sentinel://s2:26379"}, "redis"),
        ({"broker_url": "redis-host", "broker_transport": "redis"}, "redis"),
        ({"broker_url": "rabbit-host"}, "rabbitmq"),
        ({"broker_url": "rabbit-primary;amqp://rabbit-secondary//"}, "rabbitmq"),
        ({"broker_url": "sqs://"}, None),
        ({"broker_url": "memory://"}, None),
        ({"broker_url": None}, "rabbitmq"),
        ({"broker_url": None, "broker_transport": "redis"}, "redis"),
        ({"broker_url": "amqp://a//", "broker_write_url": "redis://b:6379/0"}, "redis"),
        ({"broker_url": None, "broker_transport": object()}, None),
        ({"broker_url": "amqp://guest@localhost//", "broker_transport": "redis"}, "redis"),
        ({"broker_url": "redis://localhost:6379/0", "broker_transport": "memory"}, None),
        ({"broker_url": "redis+socket:///tmp/redis.sock", "broker_transport": "amqp"}, "redis"),
        ({"broker_url": "redis://localhost:6379/0", "broker_transport": "kombu.transport.redis:Transport"}, "redis"),
        ({"broker_url": "redis://localhost:6379/0", "broker_transport": "kombu.transport.redis.Transport"}, "redis"),
        (
            {"broker_url": "amqp://guest@localhost//", "broker_transport": "kombu.transport.pyamqp:Transport"},
            "rabbitmq",
        ),
        ({"broker_url": "redis://s1:26379", "broker_transport": "kombu.transport.redis:SentinelTransport"}, "redis"),
        ({"broker_url": "redis://localhost:6379/0", "broker_transport": "kombu.transport.memory:Transport"}, None),
        ({"broker_url": "redis://localhost:6379/0", "broker_transport": "no_such_module.transport:Transport"}, None),
    ],
)
def test_broker_type(conf, expected, monkeypatch):
    from celery import Celery

    for name in ("CELERY_BROKER_URL", "CELERY_BROKER_READ_URL", "CELERY_BROKER_WRITE_URL"):
        monkeypatch.delenv(name, raising=False)

    from ddtrace.internal.datastreams.celery import _broker_type

    app = Celery("dsm_broker_type")
    app.conf.update(conf)

    assert _broker_type(app, "broker_write_url") == expected


@pytest.mark.parametrize(
    "transport_path,expected",
    [
        ("kombu.transport.redis:Transport", "redis"),
        ("kombu.transport.pyamqp:Transport", "rabbitmq"),
        ("kombu.transport.memory:Transport", None),
    ],
)
def test_broker_type_accepts_a_transport_class(transport_path, expected, monkeypatch):
    from celery import Celery
    from kombu.utils.imports import symbol_by_name

    from ddtrace.internal.datastreams.celery import _broker_type

    for name in ("CELERY_BROKER_URL", "CELERY_BROKER_READ_URL", "CELERY_BROKER_WRITE_URL"):
        monkeypatch.delenv(name, raising=False)

    app = Celery("dsm_broker_class")
    app.conf.update({"broker_url": "redis://localhost:6379/0", "broker_transport": symbol_by_name(transport_path)})

    assert _broker_type(app, "broker_write_url") == expected


@pytest.mark.parametrize(
    "env,side,expected",
    [
        ({"CELERY_BROKER_URL": "redis://env:6379/0"}, "broker_write_url", "redis"),
        ({"CELERY_BROKER_URL": "redis://env:6379/0"}, "broker_read_url", "redis"),
        ({"CELERY_BROKER_WRITE_URL": "redis://env:6379/0"}, "broker_write_url", "redis"),
        ({"CELERY_BROKER_WRITE_URL": "redis://env:6379/0"}, "broker_read_url", "rabbitmq"),
        ({"CELERY_BROKER_READ_URL": "redis://env:6379/0"}, "broker_read_url", "redis"),
        ({"CELERY_BROKER_READ_URL": "redis://env:6379/0"}, "broker_write_url", "rabbitmq"),
    ],
)
def test_broker_type_reads_celery_broker_url_environment_variables(env, side, expected, monkeypatch):
    from celery import Celery

    from ddtrace.internal.datastreams.celery import _broker_type

    for name in ("CELERY_BROKER_URL", "CELERY_BROKER_READ_URL", "CELERY_BROKER_WRITE_URL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    app = Celery("dsm_broker_env", broker="amqp://guest@localhost//")

    assert _broker_type(app, side) == expected


def test_edge_tags():
    from ddtrace.internal.datastreams.celery import _edge_tags

    assert _edge_tags("out", "", "tasks", "redis") == ["direction:out", "topic:tasks", "type:redis"]
    assert _edge_tags("in", "media", "media.image", "rabbitmq") == [
        "direction:in",
        "topic:media.image",
        "type:rabbitmq",
    ]
    assert _edge_tags("out", "broadcast", None, "rabbitmq") == [
        "direction:out",
        "exchange:broadcast",
        "type:rabbitmq",
    ]
    assert _edge_tags("in", None, None, "redis") == ["direction:in", "type:redis"]


@pytest.mark.parametrize("delay_bits", ["0000000000000000000000000101", "0000000000000000000000011110"])
def test_edge_tags_ignore_the_native_delayed_delivery_prefix(delay_bits):
    from ddtrace.internal.datastreams.celery import _edge_tags

    routing_key = ".".join(delay_bits) + ".orders.created"

    assert _edge_tags("out", "celery_delayed_27", routing_key, "rabbitmq") == [
        "direction:out",
        "topic:orders.created",
        "type:rabbitmq",
    ]


@pytest.mark.subprocess(env=DSM_ENV, err=None, parametrize={"DSM_TEST_REGISTERED": ["true", "false"]})
def test_broker_type_comes_from_the_publishing_app():
    import os
    from unittest import mock

    from celery import Celery

    from ddtrace.contrib.internal.celery.patch import patch
    from tests.contrib.celery.dsm_helpers import checkpoints
    from tests.contrib.celery.dsm_helpers import stub_agent_upload

    stub_agent_upload()
    patch()
    current = Celery("dsm_current", broker="amqp://guest@localhost//")
    current.set_current()
    publisher = Celery("dsm_publisher", broker="redis://localhost:6379/0", set_as_current=False)

    if os.environ["DSM_TEST_REGISTERED"] == "true":

        @current.task(name="dsm_celery.elsewhere", shared=False)
        def elsewhere():
            return 1

    with mock.patch("kombu.messaging.Producer.publish"):
        publisher.send_task("dsm_celery.elsewhere")

    outs = checkpoints("out")
    assert [c[0] for c in outs] == ["direction:out,topic:celery,type:redis"], outs


@pytest.mark.subprocess(env=DSM_ENV, err=None)
def test_unpatched_app_publish_sets_no_checkpoint():
    from celery import Celery

    from ddtrace.contrib.celery import patch_app
    from ddtrace.internal.datastreams import data_streams_processor
    from ddtrace.internal.datastreams.celery import dsm_celery_task_publish
    from tests.contrib.celery.dsm_helpers import stub_agent_upload

    stub_agent_upload()
    patched = patch_app(Celery("dsm_patched", broker="redis://localhost:6379/0"))
    unpatched = Celery("dsm_unpatched", broker="redis://localhost:6379/0")

    dsm_celery_task_publish(unpatched, {"headers": {"id": "1"}, "routing_key": "tasks", "body": ((), {}, {})}, None)
    assert not data_streams_processor()._buckets

    headers = {"id": "2"}
    dsm_celery_task_publish(patched, {"headers": headers, "routing_key": "tasks", "body": ((), {}, {})}, None)
    assert data_streams_processor()._buckets
    assert "dd-pathway-ctx-base64" in headers

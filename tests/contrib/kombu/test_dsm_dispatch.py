"""kombu's dispatch to the shared RabbitMQ DSM hooks. Needs no broker."""

import contextlib
from types import SimpleNamespace

import pytest

from ddtrace.contrib.internal.kombu.patch import traced_publish
from ddtrace.contrib.internal.kombu.patch import traced_receive
from ddtrace.internal import core
import ddtrace.internal.datastreams as datastreams
from ddtrace.internal.datastreams import data_streams_processor
from ddtrace.internal.datastreams import rabbitmq as rabbitmq_dsm  # also registers the shared DSM listeners
from ddtrace.internal.datastreams.processor import PROPAGATION_KEY_BASE_64
from tests.datastreams.utils import all_pathway_stat_keys
from tests.utils import override_global_config


@contextlib.contextmanager
def recorded(event):
    calls = []

    def record(*args):
        calls.append(args[:-1])

    core.on(event, record)
    try:
        yield calls
    finally:
        core.reset_listeners(event, record)


def _publish_args(body=b"payload"):
    # Positional Producer._publish args: body, priority, content_type, content_encoding, headers,
    # properties, routing_key, mandatory, immediate, exchange, declare.
    return [body, 0, "application/json", "utf-8", {}, {}, "orders", False, False, "events", []]


def _producer():
    return SimpleNamespace(_datadog_service="kombu", channel=SimpleNamespace(connection=None))


def _consumer():
    return SimpleNamespace(_datadog_service="kombu", queues=[SimpleNamespace(name="orders-queue")])


def _message():
    return SimpleNamespace(
        delivery_info={"exchange": "events", "routing_key": "orders"},
        headers={"k": "v"},
        body=b"payload",
        channel=SimpleNamespace(connection=None),
    )


@pytest.mark.parametrize("dsm_enabled", [True, False])
def test_dispatches_only_while_dsm_enabled(dsm_enabled):
    args = _publish_args()
    with override_global_config(dict(_data_streams_enabled=dsm_enabled)):
        with recorded("rabbitmq.publish.start") as published, recorded("rabbitmq.receive.post") as received:
            traced_publish(lambda *a, **k: None, _producer(), args, {})
            traced_receive(lambda *a, **k: None, _consumer(), (b"payload", _message()), {})

    if dsm_enabled:
        assert published == [("events", "orders", args[4], b"payload")]
        # The hook gets the very dict kombu sends, so the pathway header reaches the broker.
        assert published[0][2] is args[4]
        assert received == [("orders-queue", {"k": "v"}, b"payload")]
    else:
        assert published == received == []


def test_receive_survives_a_callback_that_removes_the_body():
    def callback(body, message):
        del message.body
        return "handled"

    with override_global_config(dict(_data_streams_enabled=True)):
        with recorded("rabbitmq.receive.post") as received:
            result = traced_receive(callback, _consumer(), (b"payload", _message()), {})

    assert result == "handled"
    assert received == [("orders-queue", {"k": "v"}, None)]


class _AmbiguousBody(bytes):
    """A payload whose truth test raises, like some transport buffers."""

    def __bool__(self):
        raise ValueError("ambiguous truth value")


@contextlib.contextmanager
def dsm_processor():
    with override_global_config(dict(_data_streams_enabled=True)):
        processor = data_streams_processor(reset=True)
        try:
            yield processor
        finally:
            processor._buckets.clear()
            processor.shutdown(timeout=5)
            datastreams._processor = None


def test_publish_checkpoints_a_body_whose_truth_test_raises():
    with dsm_processor():
        args = _publish_args(body=_AmbiguousBody(b"payload"))
        traced_publish(lambda *a, **k: None, _producer(), args, {})

    assert PROPAGATION_KEY_BASE_64 in args[4]


@pytest.mark.parametrize(
    "exchange,expected_tags",
    [
        ("events", "direction:out,exchange:events,has_routing_key:false,type:rabbitmq"),
        # An exchange of None carries no exchange tag.
        (None, "direction:out,has_routing_key:false,type:rabbitmq"),
    ],
)
def test_publish_tags_without_routing_key(exchange, expected_tags):
    with dsm_processor() as processor:
        rabbitmq_dsm.handle_rabbitmq_publish(exchange, "", {}, b"payload", core.context_with_data("kombu-dsm-test"))
        assert [key[0] for key in all_pathway_stat_keys(processor)] == [expected_tags]

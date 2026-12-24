"""kombu dispatches the shared RabbitMQ DSM events only while DSM is enabled. Needs no broker."""

import contextlib
from types import SimpleNamespace

import pytest

from ddtrace.contrib.internal.kombu.patch import traced_publish
from ddtrace.contrib.internal.kombu.patch import traced_receive
from ddtrace.internal import core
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


def _publish_args(exchange="events", routing_key="orders"):
    # Positional Producer._publish args: body, priority, content_type, content_encoding, headers,
    # properties, routing_key, mandatory, immediate, exchange, declare.
    return [b"payload", 0, "application/json", "utf-8", {}, {}, routing_key, False, False, exchange, []]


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
def test_publish_dispatches_only_while_dsm_enabled(dsm_enabled):
    args = _publish_args()
    with override_global_config(dict(_data_streams_enabled=dsm_enabled)):
        with recorded("rabbitmq.publish.start") as calls:
            traced_publish(lambda *a, **k: None, _producer(), args, {})

    expected = [("events", "orders", args[4], b"payload")] if dsm_enabled else []
    assert calls == expected
    if dsm_enabled:
        # The handler gets the very dict kombu sends, so the pathway header reaches the broker.
        assert calls[0][2] is args[4]


@pytest.mark.parametrize("dsm_enabled", [True, False])
def test_receive_dispatches_only_while_dsm_enabled(dsm_enabled):
    message = _message()
    with override_global_config(dict(_data_streams_enabled=dsm_enabled)):
        with recorded("rabbitmq.receive.post") as calls:
            traced_receive(lambda *a, **k: None, _consumer(), (b"payload", message), {})

    assert calls == ([("orders-queue", {"k": "v"}, b"payload")] if dsm_enabled else [])


def test_receive_uses_empty_queue_name_without_queues():
    consumer = SimpleNamespace(_datadog_service="kombu", queues=[])
    with override_global_config(dict(_data_streams_enabled=True)):
        with recorded("rabbitmq.receive.post") as calls:
            traced_receive(lambda *a, **k: None, consumer, (b"payload", _message()), {})

    assert [call[0] for call in calls] == [""]

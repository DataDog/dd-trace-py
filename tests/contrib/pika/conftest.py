import time

import pika
import pytest

from ddtrace.contrib.internal.pika.patch import patch
from ddtrace.contrib.internal.pika.patch import unpatch
from tests.contrib.config import RABBITMQ_CONFIG
from tests.utils import override_config


CONNECTION_PARAMETERS = pika.ConnectionParameters(
    host=RABBITMQ_CONFIG["host"],
    port=RABBITMQ_CONFIG["port"],
    credentials=pika.PlainCredentials(RABBITMQ_CONFIG["user"], RABBITMQ_CONFIG["password"]),
)


def connect_blocking() -> pika.BlockingConnection:
    error = None
    for _ in range(30):
        try:
            return pika.BlockingConnection(CONNECTION_PARAMETERS)
        except pika.exceptions.AMQPConnectionError as exc:
            error = exc
            time.sleep(0.25)
    raise RuntimeError("RabbitMQ did not become ready") from error


def declare_queue(channel, name="") -> str:
    """Declare an empty queue. An empty name gets a broker-named queue that is deleted with the connection.

    RabbitMQ 4 rejects transient non-exclusive queues, so a named queue is durable and the caller deletes it.
    """
    if name:
        channel.queue_declare(queue=name, durable=True)
        channel.queue_purge(queue=name)
        return name
    return channel.queue_declare(queue="", exclusive=True).method.queue


@pytest.fixture(autouse=True)
def pika_patched():
    patch()
    yield
    unpatch()


@pytest.fixture
def connection():
    conn = connect_blocking()
    try:
        yield conn
    finally:
        if conn.is_open:
            conn.close()


@pytest.fixture
def channel(connection):
    return connection.channel()


@pytest.fixture
def pika_distributed_tracing():
    with override_config("pika", {"distributed_tracing_enabled": True}):
        yield

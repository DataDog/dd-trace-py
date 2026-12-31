import hashlib
import os
import sys
import time

import confluent_kafka
from confluent_kafka import KafkaException
from confluent_kafka import TopicPartition
from confluent_kafka import admin as kafka_admin
import pytest

from ddtrace._trace.filters import TraceFilter
from ddtrace.contrib.internal.kafka.patch import patch
from ddtrace.contrib.internal.kafka.patch import unpatch
from tests.conftest import get_original_test_name
from tests.contrib.config import KAFKA_CONFIG


GROUP_ID = "test_group"
BOOTSTRAP_SERVERS = "{}:{}".format(KAFKA_CONFIG["host"], KAFKA_CONFIG["port"])


@pytest.fixture(scope="session", autouse=True)
def kafka_ready():
    deadline = time.monotonic() + 30
    last_err = None
    while time.monotonic() < deadline:
        try:
            client = kafka_admin.AdminClient({"bootstrap.servers": BOOTSTRAP_SERVERS})
            metadata = client.list_topics(timeout=2)
            if metadata.brokers:
                return
        except Exception as e:
            last_err = e
        time.sleep(0.5)
    raise RuntimeError(f"Kafka at {BOOTSTRAP_SERVERS} not ready after 30s: {last_err}")


KEY = "test_key"


def _topic_name(request: pytest.FixtureRequest) -> str:
    # todo: snapshot tests still share topics across environments because the topic name
    # is part of the snapshot. Add a per-environment suffix once snapshots can ignore it.
    topic_name = get_original_test_name(request).replace("[", "_").replace("]", "")
    if request.node.get_closest_marker("snapshot") is None:
        # The CI job runs multiple managed environments against the same broker.
        # Keep their messages and consumer offsets from sharing a topic.
        env_path = os.environ.get("VIRTUAL_ENV") or sys.prefix
        suffix = hashlib.sha256(os.fsencode(env_path)).hexdigest()[:16]
        topic_name = f"{topic_name}-{suffix}"
    return topic_name


def async_producer_callback(_exception, _message):
    """Ignore async callbacks to not fail producer tests due to no error handling."""
    pass


class KafkaConsumerPollFilter(TraceFilter):
    def process_trace(self, trace):
        # Filter out all poll spans that have no received message
        if trace[0].name == "kafka.consume" and trace[0].get_tag("kafka.received_message") == "False":
            return None

        return trace


@pytest.fixture()
def kafka_topic(request):
    topic_name = _topic_name(request)

    client = kafka_admin.AdminClient({"bootstrap.servers": BOOTSTRAP_SERVERS})
    for _, future in client.create_topics([kafka_admin.NewTopic(topic_name, 1, 1)]).items():
        try:
            future.result()
        except KafkaException:
            pass  # The topic likely already exists

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            metadata = client.list_topics(timeout=2)
            topic_md = metadata.topics.get(topic_name)
            if topic_md and not topic_md.error:
                break
        except KafkaException:
            pass
        time.sleep(0.2)

    yield topic_name


@pytest.fixture()
def empty_kafka_topic(request):
    """
    Deletes a kafka topic to clear message if it exists.
    """
    topic_name = _topic_name(request)
    client = kafka_admin.AdminClient({"bootstrap.servers": BOOTSTRAP_SERVERS})
    for _, future in client.delete_topics([topic_name]).items():
        try:
            future.result()
        except KafkaException:
            pass  # The topic likely already doesn't exist

    client = kafka_admin.AdminClient({"bootstrap.servers": BOOTSTRAP_SERVERS})
    for _, future in client.create_topics([kafka_admin.NewTopic(topic_name, 1, 1)]).items():
        try:
            future.result()
        except KafkaException:
            pass  # The topic likely already exists
    yield topic_name


@pytest.fixture
def group_id(kafka_topic):
    """Unique consumer group ID per test to avoid cross-test rebalancing under xdist."""
    return kafka_topic


@pytest.fixture
def fresh_consumer(kafka_tracer, empty_kafka_topic, group_id):
    """Consumer subscribed to a freshly created (empty) topic."""
    _consumer = confluent_kafka.Consumer(
        {
            "bootstrap.servers": BOOTSTRAP_SERVERS,
            "group.id": group_id,
            "auto.offset.reset": "earliest",
            "auto.commit.interval.ms": 500,
        }
    )
    _consumer.subscribe([empty_kafka_topic])
    yield _consumer
    _consumer.close()


@pytest.fixture
def should_filter_empty_polls():
    yield True


@pytest.fixture
def patch_kafka():
    patch()
    yield
    unpatch()


@pytest.fixture
def kafka_tracer(patch_kafka, should_filter_empty_polls, tracer):
    if should_filter_empty_polls:
        tracer.configure(trace_processors=[KafkaConsumerPollFilter()])
    try:
        yield tracer
    finally:
        tracer.flush()


@pytest.fixture
def producer(kafka_tracer):
    _producer = confluent_kafka.Producer({"bootstrap.servers": BOOTSTRAP_SERVERS})
    return _producer


@pytest.fixture
def consumer(kafka_tracer, kafka_topic, group_id):
    _consumer = confluent_kafka.Consumer(
        {
            "bootstrap.servers": BOOTSTRAP_SERVERS,
            "group.id": group_id,
            "auto.offset.reset": "earliest",
            "auto.commit.interval.ms": 500,
        }
    )

    tp = TopicPartition(kafka_topic, 0)
    tp.offset = 0  # we want to read the first message
    _consumer.commit(offsets=[tp])
    _consumer.subscribe([kafka_topic])
    yield _consumer
    _consumer.close()


@pytest.fixture
def non_auto_commit_consumer(kafka_tracer, kafka_topic, group_id):
    _consumer = confluent_kafka.Consumer(
        {
            "bootstrap.servers": BOOTSTRAP_SERVERS,
            "group.id": group_id,
            "auto.offset.reset": "earliest",
            "enable.auto.commit": False,
        }
    )
    tp = TopicPartition(kafka_topic, 0)
    tp.offset = 0  # we want to read the first message
    _consumer.commit(offsets=[tp])
    _consumer.subscribe([kafka_topic])
    yield _consumer
    _consumer.close()


@pytest.fixture
def serializing_producer(kafka_tracer):
    _producer = confluent_kafka.SerializingProducer(
        {"bootstrap.servers": BOOTSTRAP_SERVERS, "value.serializer": lambda x, y: x}
    )
    return _producer


@pytest.fixture
def deserializing_consumer(kafka_tracer, kafka_topic, group_id):
    _consumer = confluent_kafka.DeserializingConsumer(
        {
            "bootstrap.servers": BOOTSTRAP_SERVERS,
            "group.id": group_id,
            "auto.offset.reset": "earliest",
            "value.deserializer": lambda x, y: x,
        }
    )
    _consumer.subscribe([kafka_topic])
    yield _consumer
    _consumer.close()

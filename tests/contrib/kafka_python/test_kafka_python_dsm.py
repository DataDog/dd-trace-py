from kafka import TopicPartition
from kafka.structs import OffsetAndMetadata
import pytest

from ddtrace.contrib.internal.kafka_python.patch import patch
from ddtrace.contrib.internal.kafka_python.patch import unpatch
from ddtrace.internal.datastreams import data_streams_processor
from ddtrace.internal.datastreams.processor import PROPAGATION_KEY_BASE_64
from ddtrace.internal.datastreams.processor import ConsumerPartitionKey
from ddtrace.internal.datastreams.processor import DataStreamsCtx
from ddtrace.internal.datastreams.processor import PartitionKey
from tests.datastreams.utils import max_commit_offset
from tests.datastreams.utils import max_produce_offset
from tests.datastreams.utils import pathway_stats_merged

from .utils import GROUP_ID
from .utils import KEY
from .utils import PAYLOAD
from .utils import create_topic
from .utils import iterate_records
from .utils import make_consumer
from .utils import make_producer
from .utils import poll_records


@pytest.fixture(autouse=True)
def patch_kafka_python():
    patch()
    yield
    unpatch()


@pytest.fixture
def dsm_processor():
    processor = data_streams_processor(reset=True)
    assert processor is not None, "Datastream Monitoring is not enabled"
    yield processor
    processor.shutdown(timeout=5)


def _offset_and_metadata(offset):
    if len(OffsetAndMetadata._fields) == 3:
        return OffsetAndMetadata(offset, "", -1)
    return OffsetAndMetadata(offset, "")


def _cluster_id(client_cluster):
    return getattr(client_cluster, "cluster_id", None) or ""


def _produce(topic, count=1):
    producer = make_producer()
    try:
        metadata = [producer.send(topic, value=PAYLOAD, key=KEY).get(timeout=30) for _ in range(count)]
        return metadata, _cluster_id(producer._metadata)
    finally:
        producer.close()


def _edge_tags(direction, topic, cluster_id, group=None):
    tags = [f"direction:{direction}", f"topic:{topic}", "type:kafka"]
    if group:
        tags.append(f"group:{group}")
    if cluster_id:
        tags.append(f"kafka_cluster_id:{cluster_id}")
    return sorted(tags)


@pytest.mark.parametrize("read", [iterate_records, poll_records])
def test_pathway_links_consumer_to_producer(dsm_processor, read):
    topic = create_topic("pathway")
    _, producer_cluster_id = _produce(topic)

    consumer = make_consumer(topic)
    try:
        (record,) = read(consumer, 1)
        consumer_cluster_id = _cluster_id(consumer._client.cluster)
    finally:
        consumer.close(autocommit=False)

    assert any(key == PROPAGATION_KEY_BASE_64 for key, _ in record.headers)

    producer_tags = _edge_tags("out", topic, producer_cluster_id)
    consumer_tags = _edge_tags("in", topic, consumer_cluster_id, GROUP_ID)
    ctx = DataStreamsCtx(dsm_processor, 0, 0, 0)
    producer_hash = ctx._compute_hash(producer_tags, 0)
    consumer_hash = ctx._compute_hash(consumer_tags, producer_hash)

    stats = pathway_stats_merged(dsm_processor)
    assert stats[(",".join(producer_tags), producer_hash, 0)].edge_latency.count == 1
    assert stats[(",".join(consumer_tags), consumer_hash, producer_hash)].edge_latency.count == 1


def test_user_headers_are_kept(dsm_processor):
    topic = create_topic("user_headers")
    producer = make_producer()
    try:
        producer.send(topic, value=PAYLOAD, headers=[("custom", b"value")]).get(timeout=30)
    finally:
        producer.close()

    consumer = make_consumer(topic)
    try:
        (record,) = iterate_records(consumer, 1)
    finally:
        consumer.close(autocommit=False)

    header_keys = [key for key, _ in record.headers]
    assert header_keys[0] == "custom"
    assert PROPAGATION_KEY_BASE_64 in header_keys


def test_produce_offsets_tracked(dsm_processor):
    topic = create_topic("produce_offsets")
    metadata, cluster_id = _produce(topic, count=2)

    assert max_produce_offset(dsm_processor, PartitionKey(topic, 0, cluster_id)) == metadata[-1].offset


@pytest.mark.parametrize("explicit_offsets", [False, True])
def test_manual_commit_offsets_tracked(dsm_processor, explicit_offsets):
    topic = create_topic("manual_commit")
    _produce(topic, count=2)

    consumer = make_consumer(topic)
    try:
        records = iterate_records(consumer, 2)
        cluster_id = _cluster_id(consumer._client.cluster)
        if explicit_offsets:
            consumer.commit({TopicPartition(topic, 0): _offset_and_metadata(records[-1].offset + 1)})
        else:
            consumer.commit()
    finally:
        consumer.close(autocommit=False)

    key = ConsumerPartitionKey(GROUP_ID, topic, 0, cluster_id)
    assert max_commit_offset(dsm_processor, key) == records[-1].offset + 1


def test_auto_commit_offsets_tracked(dsm_processor):
    topic = create_topic("auto_commit")
    _produce(topic, count=2)

    consumer = make_consumer(topic, enable_auto_commit=True)
    try:
        records = iterate_records(consumer, 2)
        cluster_id = _cluster_id(consumer._client.cluster)
    finally:
        consumer.close()

    key = ConsumerPartitionKey(GROUP_ID, topic, 0, cluster_id)
    assert max_commit_offset(dsm_processor, key) == records[-1].offset + 1


def test_async_commit_tracked_after_success(dsm_processor):
    topic = create_topic("async_commit")
    _produce(topic, count=2)

    consumer = make_consumer(topic)
    try:
        records = iterate_records(consumer, 2)
        cluster_id = _cluster_id(consumer._client.cluster)
        key = ConsumerPartitionKey(GROUP_ID, topic, 0, cluster_id)
        done = []
        consumer.commit_async(callback=lambda offsets, response: done.append(response))
        for _ in range(50):
            if done:
                break
            consumer.poll(timeout_ms=100)
    finally:
        consumer.close(autocommit=False)

    assert done and not isinstance(done[0], Exception)
    assert max_commit_offset(dsm_processor, key) == records[-1].offset + 1


def test_produce_checkpoint_without_header_support(dsm_processor):
    from kafka import KafkaProducer

    from .utils import BOOTSTRAP_SERVERS

    topic = create_topic("old_api_version")
    producer = KafkaProducer(bootstrap_servers=BOOTSTRAP_SERVERS, api_version=(0, 10, 2))
    try:
        cluster_id = _cluster_id(producer._metadata)
        producer.send(topic, value=PAYLOAD).get(timeout=30)
    finally:
        producer.close()

    producer_tags = _edge_tags("out", topic, cluster_id)
    ctx = DataStreamsCtx(dsm_processor, 0, 0, 0)
    producer_hash = ctx._compute_hash(producer_tags, 0)
    assert (",".join(producer_tags), producer_hash, 0) in pathway_stats_merged(dsm_processor)


def test_payload_size_counts_raw_header_bytes(dsm_processor):
    from ddtrace.internal.native import DDSketch

    topic = create_topic("payload_raw_headers")
    value = b"x" * 10
    headers = [("bin", b"\xff\xfe" + b"y" * 14), ("dup", b"one"), ("dup", b"two")]
    producer = make_producer()
    try:
        producer.send(topic, value=value, headers=headers).get(timeout=30)
    finally:
        producer.close()

    consumer = make_consumer(topic)
    try:
        (record,) = iterate_records(consumer, 1)
    finally:
        consumer.close(autocommit=False)

    expected_size = (
        len(record.value or b"") + len(record.key or b"") + sum(len(key) + len(val) for key, val in record.headers)
    )
    user_header_bytes = sum(len(key) + len(val) for key, val in headers)
    assert expected_size >= len(value) + user_header_bytes + len(PROPAGATION_KEY_BASE_64)

    expected_sketch = DDSketch()
    expected_sketch.add(expected_size)

    stats = pathway_stats_merged(dsm_processor)
    assert len(stats) == 2
    for (tags, _, _), stat in stats.items():
        assert stat.payload_size.count == 1
        assert stat.payload_size.to_proto() == expected_sketch.to_proto()


def test_payload_size_uses_serialized_sizes_with_deserializer(dsm_processor):
    import json

    from kafka import KafkaConsumer

    from ddtrace.internal.native import DDSketch

    from .utils import BOOTSTRAP_SERVERS

    topic = create_topic("payload_deserialized")
    value = b"[1, 2, 3]"
    key = b"42"
    producer = make_producer()
    try:
        producer.send(topic, value=value, key=key).get(timeout=30)
    finally:
        producer.close()

    consumer = KafkaConsumer(
        topic,
        bootstrap_servers=BOOTSTRAP_SERVERS,
        group_id=GROUP_ID,
        auto_offset_reset="earliest",
        enable_auto_commit=False,
        consumer_timeout_ms=15000,
        value_deserializer=json.loads,
    )
    try:
        (record,) = iterate_records(consumer, 1)
    finally:
        consumer.close(autocommit=False)

    assert isinstance(record.value, list)

    expected_size = len(value) + len(key) + sum(len(k) + len(v) for k, v in record.headers)

    expected_sketch = DDSketch()
    expected_sketch.add(expected_size)

    stats = pathway_stats_merged(dsm_processor)
    assert len(stats) == 2
    for (tags, _, _), stat in stats.items():
        assert stat.payload_size.count == 1
        assert stat.payload_size.to_proto() == expected_sketch.to_proto()


def test_forwarded_record_keeps_one_pathway_header(dsm_processor):
    source = create_topic("forward_source")
    sink = create_topic("forward_sink")
    producer = make_producer()
    try:
        producer.send(source, value=PAYLOAD, headers=[("custom", b"value")]).get(timeout=30)
        consumer = make_consumer(source)
        try:
            (record,) = iterate_records(consumer, 1)
        finally:
            consumer.close(autocommit=False)
        producer.send(sink, value=record.value, headers=record.headers).get(timeout=30)
    finally:
        producer.close()

    consumer = make_consumer(sink)
    try:
        (forwarded,) = iterate_records(consumer, 1)
    finally:
        consumer.close(autocommit=False)

    header_keys = [key for key, _ in forwarded.headers]
    assert header_keys.count(PROPAGATION_KEY_BASE_64) == 1
    assert header_keys.count("custom") == 1

    from ddtrace.internal.native import DDSketch

    sent_size = len(forwarded.value) + sum(len(key) + len(val) for key, val in forwarded.headers)
    expected_sketch = DDSketch()
    expected_sketch.add(sent_size)
    (sink_out,) = [
        stat
        for (tags, _, _), stat in pathway_stats_merged(dsm_processor).items()
        if f"topic:{sink}" in tags.split(",") and "direction:out" in tags.split(",")
    ]
    assert sink_out.payload_size.to_proto() == expected_sketch.to_proto()


@pytest.mark.subprocess(env=dict(DD_DATA_STREAMS_ENABLED="false"))
def test_dsm_listeners_registered_while_disabled():
    from ddtrace.internal import core
    import ddtrace.internal.datastreams.kafka_python  # noqa: F401

    for event in (
        "kafka_python.send.start",
        "kafka_python.send.completed",
        "kafka_python.consume.message",
        "kafka_python.commit",
    ):
        assert core.has_listeners(event), event


def test_binary_v1_pathway_header_links_consumer(dsm_processor):
    import time

    from ddtrace.internal.datastreams.processor import PROPAGATION_KEY

    topic = create_topic("binary_v1_header")
    now = time.time()
    upstream = DataStreamsCtx(dsm_processor, 1234567890123, now, now)
    assert any(byte >= 0x80 for byte in upstream.encode())

    unpatch()
    producer = make_producer()
    try:
        producer.send(topic, value=PAYLOAD, headers=[(PROPAGATION_KEY, upstream.encode())]).get(timeout=30)
    finally:
        producer.close()
        patch()

    consumer = make_consumer(topic)
    try:
        iterate_records(consumer, 1)
        consumer_cluster_id = _cluster_id(consumer._client.cluster)
    finally:
        consumer.close(autocommit=False)

    consumer_tags = _edge_tags("in", topic, consumer_cluster_id, GROUP_ID)
    consumer_hash = DataStreamsCtx(dsm_processor, 0, 0, 0)._compute_hash(consumer_tags, upstream.hash)
    assert (",".join(consumer_tags), consumer_hash, upstream.hash) in pathway_stats_merged(dsm_processor)


def _fake_coordinator():
    from types import SimpleNamespace

    return SimpleNamespace(group_id=GROUP_ID, _client=SimpleNamespace(cluster=SimpleNamespace(cluster_id="c1")))


def test_failed_sync_commit_not_tracked(dsm_processor):
    from kafka.errors import CommitFailedError

    from ddtrace.contrib.internal.kafka_python.patch import traced_commit_offsets_sync

    def fail(*args, **kwargs):
        raise CommitFailedError("rebalanced")

    offsets = {TopicPartition("failed_sync", 0): _offset_and_metadata(5)}
    with pytest.raises(CommitFailedError):
        traced_commit_offsets_sync(fail, _fake_coordinator(), (offsets,), {})

    assert max_commit_offset(dsm_processor, ConsumerPartitionKey(GROUP_ID, "failed_sync", 0, "c1")) == 0


def test_failed_async_commit_not_tracked(dsm_processor):
    from kafka.errors import CommitFailedError
    from kafka.future import Future

    from ddtrace.contrib.internal.kafka_python.patch import traced_do_commit_offsets_async

    future = Future()
    offsets = {TopicPartition("failed_async", 0): _offset_and_metadata(5)}
    errors = []
    returned = traced_do_commit_offsets_async(lambda *args, **kwargs: future, _fake_coordinator(), (offsets,), {})
    returned.add_errback(errors.append)
    future.failure(CommitFailedError("rebalanced"))

    assert returned is future
    assert isinstance(errors[0], CommitFailedError)
    assert max_commit_offset(dsm_processor, ConsumerPartitionKey(GROUP_ID, "failed_async", 0, "c1")) == 0

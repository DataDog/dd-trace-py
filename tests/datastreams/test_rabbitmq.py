"""Pathway tags of the shared RabbitMQ DSM hooks, which kombu and aio-pika both dispatch to."""

import pytest

from ddtrace.internal import core
import ddtrace.internal.datastreams as datastreams
from ddtrace.internal.datastreams import data_streams_processor
from ddtrace.internal.datastreams import rabbitmq as rabbitmq_dsm
from ddtrace.internal.datastreams.processor import PROPAGATION_KEY_BASE_64
from ddtrace.internal.native import DDSketch
from tests.datastreams.utils import all_pathway_stat_keys
from tests.datastreams.utils import pathway_stats_merged
from tests.utils import override_global_config


@pytest.fixture
def processor():
    with override_global_config(dict(_data_streams_enabled=True)):
        processor = data_streams_processor(reset=True)
        assert processor is not None
        try:
            yield processor
        finally:
            # Clear the buckets so shutdown does not wait on flushing them.
            processor._buckets.clear()
            processor.shutdown(timeout=5)
            datastreams._processor = None


def _ctx():
    # An integration context without a span; the hooks then record no span tags.
    return core.context_with_data("rabbitmq-dsm-test")


@pytest.mark.parametrize(
    "exchange,routing_key,expected_tags",
    [
        # On the default exchange the routing key names the destination queue.
        ("", "orders", "direction:out,topic:orders,type:rabbitmq"),
        (None, "orders", "direction:out,topic:orders,type:rabbitmq"),
        ("events", "orders", "direction:out,exchange:events,has_routing_key:true,type:rabbitmq"),
        ("events", "", "direction:out,exchange:events,has_routing_key:false,type:rabbitmq"),
        ("", "", "direction:out,exchange:,has_routing_key:false,type:rabbitmq"),
        # An exchange of None carries no exchange tag.
        (None, None, "direction:out,has_routing_key:false,type:rabbitmq"),
    ],
)
def test_publish_pathway_tags(processor, exchange, routing_key, expected_tags):
    headers = {}
    rabbitmq_dsm.handle_rabbitmq_publish(exchange, routing_key, headers, b"payload", _ctx())

    assert [key[0] for key in all_pathway_stat_keys(processor)] == [expected_tags]
    assert PROPAGATION_KEY_BASE_64 in headers


def test_publish_payload_size_counts_headers_and_body_before_injection(processor):
    headers = {"k": "vv"}
    rabbitmq_dsm.handle_rabbitmq_publish("events", "orders", headers, b"body", _ctx())

    (stats,) = pathway_stats_merged(processor).values()
    injected = len(headers[PROPAGATION_KEY_BASE_64]) + len(PROPAGATION_KEY_BASE_64)
    expected = len("k") + len("vv") + len(b"body") + injected
    expected_sketch = DDSketch()
    expected_sketch.add(expected)
    assert stats.payload_size.to_proto() == expected_sketch.to_proto()


def test_receive_pathway_tags_and_parent(processor):
    headers = {}
    rabbitmq_dsm.handle_rabbitmq_publish("", "orders", headers, b"payload", _ctx())
    rabbitmq_dsm.handle_rabbitmq_receive("orders", headers, b"payload", _ctx())

    keys = {key[0]: key for key in all_pathway_stat_keys(processor)}
    produce = keys["direction:out,topic:orders,type:rabbitmq"]
    consume = keys["direction:in,topic:orders,type:rabbitmq"]
    assert consume[2] == produce[1]

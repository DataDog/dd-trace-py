"""Cost of a Kafka produce/consume hook dispatch under each DSM state.

Calls core.dispatch directly with fake client objects: no broker, and network
flushing is stubbed so the measured work stays CPU-only.
"""

import os

import bm

from ddtrace.internal import core
from ddtrace.internal.settings._config import config


TOPIC = "bench-topic"
CLUSTER_ID = "bench-cluster"
GROUP_ID = "bench-group"

# Setup changes process-global hook subscriptions, so it runs once per process.
_dsm_mode_set_up = None


class _FakeConsumer:
    _group_id = GROUP_ID
    _auto_commit = True


class _FakeMessage:
    def error(self):
        return None

    def headers(self):
        return [("bench-header", b"v")]

    def len(self):
        return 16

    def value(self):
        return b"bench-message-v"

    def key(self):
        return b"bench-key"

    def topic(self):
        return TOPIC

    def partition(self):
        return 0

    def offset(self):
        return 42


def _stub_processor_network(processor):
    # A missing processor would make the hooks return early and measure nothing.
    assert processor is not None
    processor._flush_stats_with_backoff = lambda payload: None


def _enable_dsm():
    # Read at processor creation: keeps the periodic flush thread idle during measurement.
    os.environ["_DD_TRACE_STATS_WRITER_INTERVAL"] = "3600"
    config._data_streams_enabled = True
    # Loads the hook module, subscribing its handlers.
    from ddtrace.internal.datastreams import data_streams_processor
    import ddtrace.internal.datastreams.kafka  # noqa: F401

    # DSM was off at import, and handlers never create the processor: create it here, outside the timing.
    _stub_processor_network(data_streams_processor(reset=True))


def _enable_then_rc_disable_dsm():
    from ddtrace.internal import datastreams

    if not hasattr(datastreams, "stop_data_streams_processor"):
        # Baseline without DSM remote config: DSM can only be off from startup.
        return
    import confluent_kafka  # noqa: F401

    # Same steps as the apm_tracing remote config handler.
    config._config["_data_streams_enabled"]._rc_value = True
    datastreams.start_data_streams_processor()
    _stub_processor_network(datastreams._processor)
    config._config["_data_streams_enabled"]._rc_value = False
    datastreams.stop_data_streams_processor()


def _set_up_dsm_mode(dsm_mode):
    global _dsm_mode_set_up
    if _dsm_mode_set_up is not None:
        if _dsm_mode_set_up != dsm_mode:
            raise RuntimeError(f"process already set up for dsm_mode {_dsm_mode_set_up}")
        return
    if dsm_mode == "enabled":
        _enable_dsm()
    elif dsm_mode == "rc_disabled":
        _enable_then_rc_disable_dsm()
    elif dsm_mode != "never_enabled":
        raise RuntimeError(f"Unknown dsm_mode {dsm_mode}")
    _dsm_mode_set_up = dsm_mode


class DataStreamsHooks(bm.Scenario):
    dsm_mode: str  # never_enabled, rc_disabled or enabled
    event: str  # produce or consume

    def run(self):
        _set_up_dsm_mode(self.dsm_mode)
        producer = object()
        consumer = _FakeConsumer()
        message = _FakeMessage()
        produce_args = (TOPIC, b"bench-message-v", b"bench-key")

        def produce(loops):
            for _ in range(loops):
                # The produce hook adds headers and a delivery callback, so each call gets fresh kwargs.
                core.dispatch("kafka.produce.start", (producer, produce_args, {}, False, None))

        def consume(loops):
            for _ in range(loops):
                core.dispatch("kafka.consume.start", (consumer, message, None))

        # The Kafka integration sets these items on the context around each dispatch.
        with core.context_with_data("datastreams_hooks.bench") as ctx:
            ctx.set_item("kafka_topic", TOPIC)
            ctx.set_item("kafka_cluster_id", CLUSTER_ID)
            if self.event == "produce":
                yield produce
            elif self.event == "consume":
                yield consume
            else:
                raise RuntimeError(f"Unknown event {self.event}")

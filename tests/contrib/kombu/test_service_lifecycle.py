from typing import Any

import kombu

from ddtrace import config
from ddtrace.contrib.internal.kombu.patch import patch
from ddtrace.contrib.internal.kombu.patch import unpatch
from tests.utils import TracerTestCase


class TestKombuServiceLifecycle(TracerTestCase):
    def setUp(self) -> None:
        super().setUp()
        unpatch()
        self.connection = kombu.Connection("memory://")

    def tearDown(self) -> None:
        unpatch()
        self.connection.close()
        super().tearDown()

    def _clients(self, name: str) -> tuple[kombu.Producer, kombu.Consumer]:
        queue = kombu.Queue(name, kombu.Exchange(name), routing_key=name)
        producer = self.connection.Producer()
        consumer = kombu.Consumer(self.connection, [queue], accept=["json"], callbacks=[self._receive])
        return producer, consumer

    @staticmethod
    def _receive(body: Any, message: Any) -> None:
        assert body == {"test": "data"}
        message.ack()

    def _publish_consume(self, producer: kombu.Producer, consumer: kombu.Consumer) -> None:
        queue = consumer.queues[0]
        producer.publish({"test": "data"}, exchange=queue.exchange, routing_key=queue.routing_key, declare=[queue])
        with consumer:
            self.connection.drain_events(timeout=1)

    def _assert_services(self, producer_service: str, consumer_service: str) -> None:
        spans = [span for span in self.pop_spans() if span.get_tag("component") == "kombu"]
        assert [(span.get_tag("span.kind"), span.service) for span in spans] == [
            ("producer", producer_service),
            ("consumer", consumer_service),
        ]

    @TracerTestCase.run_in_subprocess(env_overrides={"DD_TRACE_SPAN_ATTRIBUTE_SCHEMA": "v0"})
    def test_config_changes_after_patch_keep_services(self) -> None:
        with (
            self.override_global_config({"service": None}),
            self.override_config("kombu", {"service": "initial", "distributed_tracing_enabled": False}),
        ):
            producer, consumer = self._clients("config-changes")
            patch()
            config.kombu["service"] = "changed-before-first-use"
            patch()
            self._publish_consume(producer, consumer)
            self._assert_services("initial", "initial")

            config.service = "changed-global"
            config.kombu["service"] = "changed-after-first-use"
            self._publish_consume(producer, consumer)
            self._assert_services("initial", "initial")

    @TracerTestCase.run_in_subprocess(env_overrides={"DD_TRACE_SPAN_ATTRIBUTE_SCHEMA": "v0"})
    def test_repatch_keeps_used_instances_and_updates_untouched_instances(self) -> None:
        with (
            self.override_global_config({"service": None}),
            self.override_config("kombu", {"service": "initial", "distributed_tracing_enabled": False}),
        ):
            used = self._clients("repatch-used")
            untouched = self._clients("repatch-untouched")
            patch()
            self._publish_consume(*used)
            self._assert_services("initial", "initial")

            unpatch()
            config.kombu["service"] = "repatched"
            patch()
            self._publish_consume(*used)
            self._assert_services("initial", "initial")
            self._publish_consume(*untouched)
            self._assert_services("repatched", "repatched")
            self._publish_consume(*self._clients("repatch-new"))
            self._assert_services("repatched", "repatched")

    @TracerTestCase.run_in_subprocess(env_overrides={"DD_TRACE_SPAN_ATTRIBUTE_SCHEMA": "v0"})
    def test_disabled_first_use_keeps_service_after_repatch(self) -> None:
        with (
            self.override_global_config({"service": None}),
            self.override_config("kombu", {"service": "initial", "distributed_tracing_enabled": False}),
        ):
            clients = self._clients("disabled-first-use")
            patch()
            self.tracer.enabled = False
            try:
                self._publish_consume(*clients)
                assert not self.pop_spans()
            finally:
                self.tracer.enabled = True

            unpatch()
            config.kombu["service"] = "repatched"
            patch()
            self._publish_consume(*clients)
            self._assert_services("initial", "initial")

    @TracerTestCase.run_in_subprocess(env_overrides={"DD_TRACE_SPAN_ATTRIBUTE_SCHEMA": "v0"})
    def test_producer_keeps_parent_service_inheritance(self) -> None:
        with (
            self.override_global_config({"service": "global-initial"}),
            self.override_config("kombu", {"service": "consumer-initial", "distributed_tracing_enabled": False}),
        ):
            patch()
            clients = self._clients("parent-service")
            config.service = None
            config.kombu["service"] = "changed"
            with self.tracer.trace("parent", service="parent-service"):
                self._publish_consume(*clients)
            self._assert_services("parent-service", "consumer-initial")

    @TracerTestCase.run_in_subprocess(env_overrides={"DD_TRACE_SPAN_ATTRIBUTE_SCHEMA": "v1"})
    def test_schema_service_is_resolved_at_patch_time(self) -> None:
        with (
            self.override_global_config({"service": "global-initial"}),
            self.override_config("kombu", {"service": "integration-service", "distributed_tracing_enabled": False}),
        ):
            patch()
            config.service = "global-changed"
            self._publish_consume(*self._clients("schema-service"))
            self._assert_services("global-initial", "global-initial")

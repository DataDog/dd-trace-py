from types import SimpleNamespace

from azure.eventhub import EventData
from azure.eventhub import EventDataBatch

from ddtrace.contrib.internal.azure_eventhubs.patch import _patched_send_batch
from ddtrace.contrib.internal.azure_eventhubs.patch import _patched_send_event
from ddtrace.contrib.internal.azure_eventhubs.patch import get_version
from ddtrace.contrib.internal.azure_eventhubs.patch import patch


try:
    from ddtrace.contrib.internal.azure_eventhubs.patch import unpatch
except ImportError:
    unpatch = None
from tests.contrib.patch import PatchTestCase
from tests.utils import TracerSpanContainer
from tests.utils import override_config


class TestAzureEventHubsPatch(PatchTestCase.Base):
    __integration_name__ = "azure_eventhubs"
    __module_name__ = "azure.eventhub"
    __patch_func__ = patch
    __unpatch_func__ = unpatch
    __get_version__ = get_version

    def assert_module_patched(self, azure_eventhubs):
        self.assert_wrapped(azure_eventhubs.EventDataBatch.add)
        self.assert_wrapped(azure_eventhubs.EventHubProducerClient.__init__)
        self.assert_wrapped(azure_eventhubs.EventHubProducerClient.create_batch)
        self.assert_wrapped(azure_eventhubs.EventHubProducerClient.send_event)
        self.assert_wrapped(azure_eventhubs.EventHubProducerClient.send_batch)
        self.assert_wrapped(azure_eventhubs.EventHubProducerClient._buffered_send_event)
        self.assert_wrapped(azure_eventhubs.EventHubProducerClient._buffered_send_batch)

    def assert_not_module_patched(self, azure_eventhubs):
        self.assert_not_wrapped(azure_eventhubs.EventDataBatch.add)
        self.assert_not_wrapped(azure_eventhubs.EventHubProducerClient.__init__)
        self.assert_not_wrapped(azure_eventhubs.EventHubProducerClient.create_batch)
        self.assert_not_wrapped(azure_eventhubs.EventHubProducerClient.send_event)
        self.assert_not_wrapped(azure_eventhubs.EventHubProducerClient.send_batch)
        self.assert_not_wrapped(azure_eventhubs.EventHubProducerClient._buffered_send_event)
        self.assert_not_wrapped(azure_eventhubs.EventHubProducerClient._buffered_send_batch)

    def assert_not_module_double_patched(self, azure_eventhubs):
        self.assert_not_double_wrapped(azure_eventhubs.EventDataBatch.add)
        self.assert_not_double_wrapped(azure_eventhubs.EventHubProducerClient.__init__)
        self.assert_not_double_wrapped(azure_eventhubs.EventHubProducerClient.create_batch)
        self.assert_not_double_wrapped(azure_eventhubs.EventHubProducerClient.send_event)
        self.assert_not_double_wrapped(azure_eventhubs.EventHubProducerClient.send_batch)
        self.assert_not_double_wrapped(azure_eventhubs.EventHubProducerClient._buffered_send_event)
        self.assert_not_double_wrapped(azure_eventhubs.EventHubProducerClient._buffered_send_batch)


class TestAzureEventHubsAioPatch(PatchTestCase.Base):
    __integration_name__ = "azure_eventhubs"
    __module_name__ = "azure.eventhub.aio"
    __patch_func__ = patch
    __unpatch_func__ = unpatch
    __get_version__ = get_version

    def assert_module_patched(self, azure_eventhubs):
        self.assert_wrapped(azure_eventhubs.EventHubProducerClient.__init__)
        self.assert_wrapped(azure_eventhubs.EventHubProducerClient.create_batch)
        self.assert_wrapped(azure_eventhubs.EventHubProducerClient.send_event)
        self.assert_wrapped(azure_eventhubs.EventHubProducerClient.send_batch)
        self.assert_wrapped(azure_eventhubs.EventHubProducerClient._buffered_send_event)
        self.assert_wrapped(azure_eventhubs.EventHubProducerClient._buffered_send_batch)

    def assert_not_module_patched(self, azure_eventhubs):
        self.assert_not_wrapped(azure_eventhubs.EventHubProducerClient.__init__)
        self.assert_not_wrapped(azure_eventhubs.EventHubProducerClient.create_batch)
        self.assert_not_wrapped(azure_eventhubs.EventHubProducerClient.send_event)
        self.assert_not_wrapped(azure_eventhubs.EventHubProducerClient.send_batch)
        self.assert_not_wrapped(azure_eventhubs.EventHubProducerClient._buffered_send_event)
        self.assert_not_wrapped(azure_eventhubs.EventHubProducerClient._buffered_send_batch)

    def assert_not_module_double_patched(self, azure_eventhubs):
        self.assert_not_double_wrapped(azure_eventhubs.EventHubProducerClient.__init__)
        self.assert_not_double_wrapped(azure_eventhubs.EventHubProducerClient.create_batch)
        self.assert_not_double_wrapped(azure_eventhubs.EventHubProducerClient.send_event)
        self.assert_not_double_wrapped(azure_eventhubs.EventHubProducerClient.send_batch)
        self.assert_not_double_wrapped(azure_eventhubs.EventHubProducerClient._buffered_send_event)
        self.assert_not_double_wrapped(azure_eventhubs.EventHubProducerClient._buffered_send_batch)


def test_send_with_a_client_created_without_tracing(test_spans: TracerSpanContainer) -> None:
    client = SimpleNamespace(eventhub_name="eh1")

    assert _patched_send_event(lambda event_data: "sent", client, (EventData("body"),), {}) == "sent"

    (span,) = test_spans.pop()
    assert span.resource == "eh1"
    assert span.get_tag("network.destination.name") is None


def test_batch_properties_are_not_read_without_propagation(test_spans: TracerSpanContainer) -> None:
    client = SimpleNamespace(eventhub_name="eh1")
    batch = EventDataBatch(max_size_in_bytes=1000)
    batch._internal_events.append(SimpleNamespace())

    with override_config("azure_eventhubs", {"distributed_tracing": False}):
        assert _patched_send_batch(lambda event_data_batch: "sent", client, (batch,), {}) == "sent"

    (span,) = test_spans.pop()
    assert span.get_tag("messaging.batch_count") == "1"
    assert span._get_links() == []

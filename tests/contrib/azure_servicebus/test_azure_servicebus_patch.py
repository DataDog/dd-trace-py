from types import SimpleNamespace

from azure.servicebus import ServiceBusMessage
from azure.servicebus.amqp import AmqpAnnotatedMessage
import pytest

from ddtrace.contrib.internal.azure_servicebus.patch import _patched_send_messages
from ddtrace.contrib.internal.azure_servicebus.patch import get_version
from ddtrace.contrib.internal.azure_servicebus.patch import patch


try:
    from ddtrace.contrib.internal.azure_servicebus.patch import unpatch
except ImportError:
    unpatch = None
from tests.contrib.patch import PatchTestCase
from tests.utils import TracerSpanContainer
from tests.utils import override_config


class TestAzureServiceBusPatch(PatchTestCase.Base):
    __integration_name__ = "azure_servicebus"
    __module_name__ = "azure.servicebus"
    __patch_func__ = patch
    __unpatch_func__ = unpatch
    __get_version__ = get_version

    def assert_module_patched(self, azure_servicebus):
        self.assert_wrapped(azure_servicebus.ServiceBusMessageBatch.add_message)
        self.assert_wrapped(azure_servicebus.ServiceBusSender.create_message_batch)
        self.assert_wrapped(azure_servicebus.ServiceBusSender.send_messages)
        self.assert_wrapped(azure_servicebus.ServiceBusSender.schedule_messages)

    def assert_not_module_patched(self, azure_servicebus):
        self.assert_not_wrapped(azure_servicebus.ServiceBusMessageBatch.add_message)
        self.assert_not_wrapped(azure_servicebus.ServiceBusSender.create_message_batch)
        self.assert_not_wrapped(azure_servicebus.ServiceBusSender.send_messages)
        self.assert_not_wrapped(azure_servicebus.ServiceBusSender.schedule_messages)

    def assert_not_module_double_patched(self, azure_servicebus):
        self.assert_not_double_wrapped(azure_servicebus.ServiceBusMessageBatch.add_message)
        self.assert_not_double_wrapped(azure_servicebus.ServiceBusSender.create_message_batch)
        self.assert_not_double_wrapped(azure_servicebus.ServiceBusSender.send_messages)
        self.assert_not_double_wrapped(azure_servicebus.ServiceBusSender.schedule_messages)


class TestAzureServiceBusAioPatch(PatchTestCase.Base):
    __integration_name__ = "azure_servicebus"
    __module_name__ = "azure.servicebus.aio"
    __patch_func__ = patch
    __unpatch_func__ = unpatch
    __get_version__ = get_version

    def assert_module_patched(self, azure_servicebus):
        self.assert_wrapped(azure_servicebus.ServiceBusSender.create_message_batch)
        self.assert_wrapped(azure_servicebus.ServiceBusSender.send_messages)
        self.assert_wrapped(azure_servicebus.ServiceBusSender.schedule_messages)

    def assert_not_module_patched(self, azure_servicebus):
        self.assert_not_wrapped(azure_servicebus.ServiceBusSender.create_message_batch)
        self.assert_not_wrapped(azure_servicebus.ServiceBusSender.send_messages)
        self.assert_not_wrapped(azure_servicebus.ServiceBusSender.schedule_messages)

    def assert_not_module_double_patched(self, azure_servicebus):
        self.assert_not_double_wrapped(azure_servicebus.ServiceBusSender.create_message_batch)
        self.assert_not_double_wrapped(azure_servicebus.ServiceBusSender.send_messages)
        self.assert_not_double_wrapped(azure_servicebus.ServiceBusSender.schedule_messages)


def test_send_without_a_message_has_a_component(test_spans: TracerSpanContainer) -> None:
    sender = SimpleNamespace(entity_name="queue1", fully_qualified_namespace="namespace")

    _patched_send_messages(lambda message: None, sender, (None,), {})

    (span,) = test_spans.pop()
    assert span.get_tag("component") == "azure_servicebus"


@pytest.mark.parametrize("propagation", (True, False))
def test_list_messages_get_the_same_headers(test_spans: TracerSpanContainer, propagation: bool) -> None:
    sender = SimpleNamespace(entity_name="queue1", fully_qualified_namespace="namespace")
    first = ServiceBusMessage("body", application_properties={"key": "value"})
    second = AmqpAnnotatedMessage(data_body=b"body")
    sent = []

    def send(message):
        # The headers are there before the client sends.
        sent.append((dict(first.application_properties), dict(second.application_properties or {})))

    with override_config("azure_servicebus", {"distributed_tracing": propagation}):
        _patched_send_messages(send, sender, ([first, second, {"body": "other"}],), {})

    (span,) = test_spans.pop()
    ((first_sent, second_sent),) = sent
    assert first_sent.pop("key") == "value"
    assert first_sent == second_sent
    if propagation:
        assert first_sent["x-datadog-parent-id"] == str(span.span_id)
    else:
        assert first_sent == {}
        assert second.application_properties is None

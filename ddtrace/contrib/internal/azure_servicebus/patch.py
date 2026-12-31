import azure.servicebus as azure_servicebus
import azure.servicebus.aio as azure_servicebus_aio
from azure.servicebus.amqp import AmqpAnnotatedMessage
from wrapt import wrap_function_wrapper as _w

from ddtrace import config
from ddtrace.contrib.internal.azure_messaging import AzureMessaging
from ddtrace.contrib.internal.azure_messaging import create_batch_wrapper
from ddtrace.contrib.internal.azure_messaging import create_batch_wrapper_async
from ddtrace.contrib.internal.trace_utils import unwrap as _u
from ddtrace.ext import azure_servicebus as azure_servicebusx
from ddtrace.internal.schema import schematize_service_name
from ddtrace.internal.settings._config import _get_config
from ddtrace.internal.utils.formats import asbool


config._add(
    "azure_servicebus",
    dict(
        _default_service=schematize_service_name("azure_servicebus"),
        distributed_tracing=asbool(_get_config("DD_AZURE_SERVICEBUS_DISTRIBUTED_TRACING", default=True)),
        batch_links=asbool(_get_config("DD_TRACE_AZURE_SERVICEBUS_BATCH_LINKS_ENABLED", default=True)),
    ),
)


_SERVICEBUS = AzureMessaging(
    config=config.azure_servicebus,
    ext=azure_servicebusx,
    message=azure_servicebus.ServiceBusMessage,
    amqp_message=AmqpAnnotatedMessage,
    batch=azure_servicebus.ServiceBusMessageBatch,
    batch_messages="_messages",
    properties_attr=lambda message: "application_properties",
)


def get_version() -> str:
    return getattr(azure_servicebus, "__version__", "")


def _supported_versions() -> dict[str, str]:
    return {"azure.servicebus": ">=7.14.0"}


def patch():
    for azure_servicebus_module in (azure_servicebus, azure_servicebus_aio):
        _patch(azure_servicebus_module)


def _patch(azure_servicebus_module):
    """
    Patch `azure.servicebus` modules for tracing
    """
    # Check to see if we have patched module yet or not
    if getattr(azure_servicebus_module, "_datadog_patch", False):
        return
    azure_servicebus_module._datadog_patch = True

    if azure_servicebus_module.__name__ == "azure.servicebus.aio":
        _w("azure.servicebus.aio", "ServiceBusSender.create_message_batch", _patched_create_message_batch_async)
        _w("azure.servicebus.aio", "ServiceBusSender.send_messages", _patched_send_messages_async)
        _w("azure.servicebus.aio", "ServiceBusSender.schedule_messages", _patched_schedule_messages_async)
    else:
        _w("azure.servicebus", "ServiceBusMessageBatch.add_message", _patched_add_message)
        _w("azure.servicebus", "ServiceBusSender.create_message_batch", _patched_create_message_batch)
        _w("azure.servicebus", "ServiceBusSender.send_messages", _patched_send_messages)
        _w("azure.servicebus", "ServiceBusSender.schedule_messages", _patched_schedule_messages)


def _sender_target(sender):
    return sender.entity_name, sender.fully_qualified_namespace


def _batch_target(batch):
    if not config.azure_servicebus.batch_links:
        return None
    return batch._dd_entity_name, batch._dd_fully_qualified_namespace


def _annotate_batch(batch, sender):
    batch._dd_entity_name, batch._dd_fully_qualified_namespace = _sender_target(sender)


_patched_create_message_batch = create_batch_wrapper(config.azure_servicebus, _annotate_batch)
_patched_create_message_batch_async = create_batch_wrapper_async(config.azure_servicebus, _annotate_batch)
_patched_add_message = _SERVICEBUS.producer_wrapper(azure_servicebusx.CREATE, "message", _batch_target)
_patched_send_messages = _SERVICEBUS.producer_wrapper(azure_servicebusx.SEND, "message", _sender_target)
_patched_send_messages_async = _SERVICEBUS.producer_wrapper_async(azure_servicebusx.SEND, "message", _sender_target)
_patched_schedule_messages = _SERVICEBUS.producer_wrapper(azure_servicebusx.SEND, "messages", _sender_target)
_patched_schedule_messages_async = _SERVICEBUS.producer_wrapper_async(
    azure_servicebusx.SEND, "messages", _sender_target
)


def unpatch():
    for azure_servicebus_module in (azure_servicebus, azure_servicebus_aio):
        _unpatch(azure_servicebus_module)


def _unpatch(azure_servicebus_module):
    if not getattr(azure_servicebus_module, "_datadog_patch", False):
        return
    azure_servicebus_module._datadog_patch = False

    _u(azure_servicebus_module.ServiceBusSender, "create_message_batch")
    _u(azure_servicebus_module.ServiceBusSender, "send_messages")
    _u(azure_servicebus_module.ServiceBusSender, "schedule_messages")

    if azure_servicebus_module.__name__ == "azure.servicebus":
        _u(azure_servicebus_module.ServiceBusMessageBatch, "add_message")
